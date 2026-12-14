"""Offline regression tests for MA-01 through MA-06."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.schemas import chat_tools as schema
from app.schemas.chat import ChatMessageIn
from app.schemas.request_plan import RequestPlan
from app.services import chat_selection, chat_synthesis, chat_tools, plan_resolver, structured_planner
from app.services.ai_context import AIContext, AIExecutionMode, _MODE_CAPABILITIES


def _ctx(customer_id=None, conversation_id=None) -> AIContext:
    return AIContext(
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        customer_id=customer_id or uuid4(),
        ticket_id=None,
        conversation_id=conversation_id or uuid4(),
        capabilities=_MODE_CAPABILITIES[AIExecutionMode.CUSTOMER_REQUEST],
        correlation_id="test-ma-defects",
    )


def test_ma01_chat_message_in_accepts_order_id():
    oid = uuid4()
    msg = ChatMessageIn(client_message_id=uuid4(), message="What is its status?", order_id=oid)
    assert msg.order_id == oid


def test_ma01_selected_order_used_instead_of_latest_and_unavailable_not_substituted(monkeypatch):
    selected_id = uuid4()
    latest_id = uuid4()
    ctx = _ctx()

    monkeypatch.setattr(plan_resolver.ownership, "assert_can_access_order", AsyncMock(return_value={"id": selected_id}))
    monkeypatch.setattr(plan_resolver.order_rows, "list_customer_page", AsyncMock(return_value=[{"id": latest_id}]))

    plan = RequestPlan.model_validate(
        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "active"}}
    )
    resolved = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=plan,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="What did I pay for this order?",
                selected_order_id=selected_id,
            ),
        )
    )
    assert resolved.status == "resolved"
    assert isinstance(resolved.execution, plan_resolver.ResolvedToolExecution)
    assert resolved.execution.resolved_entity_id == selected_id

    # When selected order is unavailable (foreign/missing), never fall back to latest order.
    latest_plan = RequestPlan.model_validate(
        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}}
    )
    unavailable = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=latest_plan,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="What did I pay for this order?",
                selected_order_unavailable=True,
            ),
        )
    )
    assert unavailable.status == "resource_unavailable"


def test_ma02_order_list_date_and_status_grounding_and_pagination():
    ctx = _ctx()
    plan = RequestPlan.model_validate(
        {
            "intent": "order",
            "operation": "list_orders",
            "entity": {"type": "order", "selector": "none"},
            "parameters": {"status": "delivered", "date_from": "2026-12-14", "date_to": "2026-12-14"},
        }
    )

    async def _run():
        cursor = AsyncMock()
        # Mock commerce_owner
        orig = plan_resolver.ownership.commerce_owner
        plan_resolver.ownership.commerce_owner = AsyncMock(return_value=ctx.customer_id)
        try:
            ok = await plan_resolver.validate_and_resolve(
                cursor,
                plan=plan,
                context=ctx,
                resolution_context=plan_resolver.PlanResolutionContext(
                    question="show me all delivered order place on 2026-12-14",
                ),
            )
            hallucinated_date = await plan_resolver.validate_and_resolve(
                cursor,
                plan=plan,
                context=ctx,
                resolution_context=plan_resolver.PlanResolutionContext(
                    question="show me all delivered orders",
                ),
            )
            return ok, hallucinated_date
        finally:
            plan_resolver.ownership.commerce_owner = orig

    ok, hallucinated_date = asyncio.run(_run())
    assert ok.status == "resolved"
    assert isinstance(ok.execution, plan_resolver.ResolvedToolExecution)
    assert ok.execution.arguments.status == "delivered"
    assert ok.execution.arguments.date_from == "2026-12-14"
    assert ok.execution.arguments.date_to == "2026-12-14"
    assert hallucinated_date.status == "invalid_parameters"

    # Pagination clarity in deterministic fallback
    rows = (
        schema.Order(
            id=uuid4(),
            status="delivered",
            total=Decimal("99.90"),
            currency="INR",
            created_at=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        ),
    )
    resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.LIST_ORDERS,
        result=schema.Success(outcome="ok", payload=schema.Records(rows=rows, limit=1, offset=0, has_more=True)),
        evidence=chat_tools.Evidence(),
        truncated=True,
    )
    text = chat_synthesis.deterministic_fallback(resp, "show me all delivered order place on 2026-12-14")
    assert "more orders are available" in text.lower()


def test_ma03_numbered_and_natural_order_references(monkeypatch):
    o1, o2, o3 = uuid4(), uuid4(), uuid4()
    ctx = _ctx()
    monkeypatch.setattr(plan_resolver.ownership, "assert_can_access_order", AsyncMock(return_value={"id": o1}))
    monkeypatch.setattr(plan_resolver.ownership, "commerce_owner", AsyncMock(return_value=ctx.customer_id))
    monkeypatch.setattr(
        plan_resolver.confirmations_repository,
        "get_authoritative_order_state",
        AsyncMock(return_value={"status": "pending", "total": Decimal("199.90"), "currency": "INR"}),
    )

    assert chat_selection.result_position("cancel the order 1.") == 1
    assert chat_selection.result_position("check order #2") == 2
    assert chat_selection.result_position("the second one") == 2
    assert chat_selection.is_last_in_list("cancel the last one from this list") is True

    prev_ref = ("order_list", (o1, o2, o3))
    plan_pos1 = RequestPlan.model_validate(
        {"intent": "order", "operation": "cancel_order", "entity": {"type": "order", "selector": "reference", "position": 1}, "parameters": {}}
    )
    res1 = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=plan_pos1,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="cancel the order 1.",
                previous_reference=prev_ref,
                prior_reference_loaded=True,
            ),
            enabled_confirmation_operations=frozenset({"cancel_order"}),
        )
    )
    assert res1.status == "prepare_confirmation"
    assert res1.execution.target_resource_id == o1

    # "the last one from this list" -> resolves to o3
    plan_last = RequestPlan.model_validate(
        {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "reference"}}
    )
    res_last = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=plan_last,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="show the last one from this list",
                previous_reference=prev_ref,
                prior_reference_loaded=True,
            ),
        )
    )
    assert res_last.status == "resolved"
    assert res_last.execution.resolved_entity_id == o3

    # "that delivered order" -> uniquely resolves via DB status filter on previous list
    monkeypatch.setattr(
        plan_resolver.order_rows,
        "find_orders_by_attributes",
        AsyncMock(return_value=[{"id": o2, "status": "delivered", "total": Decimal("99.90"), "currency": "INR", "created_at": datetime(2026, 12, 14, tzinfo=UTC)}]),
    )
    res_deliv = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=plan_last,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="show that delivered order",
                previous_reference=prev_ref,
                prior_reference_loaded=True,
                active_topic="order",
            ),
        )
    )
    assert res_deliv.status == "resolved"
    assert res_deliv.execution.resolved_entity_id == o2


def test_ma04_descriptive_attribute_resolution_single_multiple_none_and_delivered_refusal(monkeypatch):
    oid = uuid4()
    ctx = _ctx()
    monkeypatch.setattr(plan_resolver.ownership, "commerce_owner", AsyncMock(return_value=ctx.customer_id))

    plan = RequestPlan.model_validate(
        {
            "intent": "order",
            "operation": "cancel_order",
            "entity": {
                "type": "order",
                "selector": "filter",
                "order_date": "2026-12-14",
                "order_status": "delivered",
                "order_total": "99.90",
                "order_currency": "INR",
            },
            "parameters": {},
        }
    )

    # Single delivered match -> deterministic cancellation-ineligible message + return hint, no confirmation
    monkeypatch.setattr(
        plan_resolver.order_rows,
        "find_orders_by_attributes",
        AsyncMock(return_value=[{"id": oid, "status": "delivered", "total": Decimal("99.90"), "currency": "INR", "created_at": datetime(2026, 12, 14, tzinfo=UTC)}]),
    )
    monkeypatch.setattr(
        plan_resolver.confirmations_repository,
        "get_authoritative_order_state",
        AsyncMock(return_value={"status": "delivered", "total": Decimal("99.90"), "currency": "INR"}),
    )
    res_single = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=plan,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="i want to cancel the order that is placed on 2026-12-14, is delivered and totals ₹99.90."
            ),
            enabled_confirmation_operations=frozenset({"cancel_order"}),
        )
    )
    assert res_single.status == "resource_unavailable"
    assert "cannot be cancelled" in (res_single.message or "").lower()
    assert "return" in (res_single.message or "").lower()

    # Multiple matches -> specific clarification
    monkeypatch.setattr(
        plan_resolver.order_rows,
        "find_orders_by_attributes",
        AsyncMock(return_value=[
            {"id": uuid4(), "status": "delivered", "total": Decimal("99.90"), "currency": "INR", "created_at": datetime(2026, 12, 14, tzinfo=UTC)},
            {"id": uuid4(), "status": "delivered", "total": Decimal("99.90"), "currency": "INR", "created_at": datetime(2026, 12, 14, tzinfo=UTC)},
        ]),
    )
    res_multi = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=plan,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="i want to cancel the order that is placed on 2026-12-14, is delivered and totals ₹99.90."
            ),
            enabled_confirmation_operations=frozenset({"cancel_order"}),
        )
    )
    assert res_multi.status == "clarify"
    assert res_multi.clarification_reason == "multiple_orders"

    # Zero matches -> no matching order found
    monkeypatch.setattr(plan_resolver.order_rows, "find_orders_by_attributes", AsyncMock(return_value=[]))
    res_none = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=plan,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(
                question="i want to cancel the order that is placed on 2026-12-14, is delivered and totals ₹99.90."
            ),
            enabled_confirmation_operations=frozenset({"cancel_order"}),
        )
    )
    assert res_none.status == "resource_unavailable"
    assert "no matching order" in (res_none.message or "").lower()


@pytest.mark.parametrize(
    ("question", "expected_status", "expected_op"),
    [
        ("What is the cancellation policy?", "resolved", "rag_query"),
        ("How can I cancel an order?", "resolved", "rag_query"),
        ("What happens if I cancel?", "resolved", "rag_query"),
        ("What if I cancel my order?", "resolved", "rag_query"),
        ("Don't cancel my order.", "clarify", "clarify"),
        ('He said "cancel my order" in the email.', "clarify", "clarify"),
        ("Can I cancel my order?", "resolved", "get_order"),
    ],
)
def test_ma05_policy_eligibility_negation_quote_never_create_confirmations(
    monkeypatch, question: str, expected_status: str, expected_op: str
):
    oid = uuid4()
    ctx = _ctx()
    monkeypatch.setattr(plan_resolver.ownership, "commerce_owner", AsyncMock(return_value=ctx.customer_id))
    monkeypatch.setattr(plan_resolver.order_rows, "list_customer_page", AsyncMock(return_value=[{"id": oid}]))

    # Even if an untrusted planner misclassifies these as cancel_order, resolver must never prepare confirmation.
    misclassified_cancel = RequestPlan.model_validate(
        {"intent": "order", "operation": "cancel_order", "entity": {"type": "order", "selector": "latest"}, "parameters": {}}
    )
    res = asyncio.run(
        plan_resolver.validate_and_resolve(
            AsyncMock(),
            plan=misclassified_cancel,
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(question=question),
            enabled_confirmation_operations=frozenset({"cancel_order"}),
        )
    )
    assert res.status == expected_status
    assert res.operation == expected_op
    assert res.status != "prepare_confirmation"


def test_ma01_prepare_chat_forwards_order_id_in_new_and_replay_paths(monkeypatch):
    from contextlib import asynccontextmanager
    from app.services import chat as chat_service

    conv_id = uuid4()
    user_id = uuid4()
    order_id = uuid4()
    client_msg_id = uuid4()
    payload = ChatMessageIn(
        client_message_id=client_msg_id,
        message="What did I pay for this order?",
        order_id=order_id,
    )

    class _FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeConn:
        def cursor(self):
            return _FakeCursor()

        @asynccontextmanager
        async def transaction(self):
            yield

    class _FakePool:
        @asynccontextmanager
        async def connection(self):
            yield _FakeConn()

    class _FakeLease:
        durable = None

        async def release(self):
            return None

    async def _run(is_new: bool):
        existing_row = None if is_new else {"id": uuid4(), "content": payload.message}
        monkeypatch.setattr(
            chat_service.conversations_repository,
            "create_if_absent",
            AsyncMock(return_value=True),
        )
        monkeypatch.setattr(
            chat_service.conversations_repository,
            "get_conversation",
            AsyncMock(return_value={"id": conv_id, "user_id": user_id}),
        )
        monkeypatch.setattr(
            chat_service,
            "build_customer_request_context",
            AsyncMock(return_value=SimpleNamespace(customer_id=user_id)),
        )
        monkeypatch.setattr(
            chat_service.messages_repository,
            "get_by_client_message_id",
            AsyncMock(return_value=existing_row),
        )
        monkeypatch.setattr(
            chat_service.messages_repository,
            "insert_user_message",
            AsyncMock(return_value={"id": uuid4(), "content": payload.message}),
        )
        monkeypatch.setattr(chat_service.messages_repository, "get_owned_reply", AsyncMock(return_value={"id": uuid4()}))
        monkeypatch.setattr(chat_service.durable_admission, "admit", AsyncMock(return_value=None))
        monkeypatch.setattr(chat_service.durable_admission, "acquire", AsyncMock(return_value=object()))
        monkeypatch.setattr(chat_service.conversations_repository, "touch", AsyncMock(return_value=1))

        return await chat_service.prepare_chat(
            _FakePool(),
            user_id=user_id,
            payload=chat_service.ChatIn(
                conversation_id=conv_id,
                client_message_id=client_msg_id,
                message=payload.message,
                order_id=order_id,
            ),
            admission=SimpleNamespace(acquire=AsyncMock(return_value=_FakeLease())),
            observation=SimpleNamespace(finish=lambda *a, **kw: None),
        )

    prepared_new = asyncio.run(_run(True))
    assert prepared_new.order_id == order_id

    prepared_replay = asyncio.run(_run(False))
    assert prepared_replay.order_id == order_id


def test_ma01_selected_order_answers_for_all_seven_order_facts(monkeypatch):
    oid = uuid4()
    pid = uuid4()
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    item = schema.OrderItem(
        id=uuid4(),
        product_id=pid,
        current_name="Quiet Kettle",
        current_sku="QK-001",
        quantity=2,
        unit_price_at_purchase=Decimal("450.00"),
        line_total=Decimal("900.00"),
    )
    paid_order = schema.OrderDetail(
        id=oid,
        status="confirmed",
        total=Decimal("900.00"),
        currency="INR",
        created_at=now,
        items=(item,),
        has_more_items=False,
        payment_status="succeeded",
    )
    paid_resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_ORDER,
        result=schema.Success[schema.OrderDetail](outcome="ok", payload=paid_order),
        evidence=chat_tools.Evidence(orders=(oid,)),
    )

    # 1. Total
    total_reply = chat_synthesis.deterministic_fallback(paid_resp, "What is the total for this order?")
    assert "₹900" in total_reply

    # 2. Amount actually paid (paid vs unpaid)
    paid_reply = chat_synthesis.deterministic_fallback(paid_resp, "What did I pay for this order?")
    assert "You paid ₹900" in paid_reply
    assert "succeeded" in paid_reply

    unpaid_order = paid_order.model_copy(update={"status": "pending", "payment_status": "pending"})
    unpaid_resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_ORDER,
        result=schema.Success[schema.OrderDetail](outcome="ok", payload=unpaid_order),
        evidence=chat_tools.Evidence(orders=(oid,)),
    )
    unpaid_reply = chat_synthesis.deterministic_fallback(unpaid_resp, "What did I pay for this order?")
    assert "No payment has been completed" in unpaid_reply
    assert "₹0" in unpaid_reply

    # 3. Products
    products_reply = chat_synthesis.deterministic_fallback(paid_resp, "What products are in this order?")
    assert "Quiet Kettle" in products_reply
    assert "2 × Quiet Kettle" in products_reply

    # 4. Status
    status_reply = chat_synthesis.deterministic_fallback(paid_resp, "What is the status of this order?")
    assert "confirmed" in status_reply

    # 5. Cancellation eligibility
    cancel_elig_reply = chat_synthesis.deterministic_fallback(paid_resp, "Is this order eligible for cancellation?")
    assert "eligible for cancellation" in cancel_elig_reply

    # 6. Return eligibility (deterministic backend check_return_policy)
    monkeypatch.setattr(chat_tools.ownership, "assert_can_access_order", AsyncMock(return_value={"id": oid}))
    monkeypatch.setattr(
        chat_tools.returns_repository,
        "preview_order_return_eligibility",
        AsyncMock(
            return_value={
                "eligible": True,
                "reason_code": "eligible",
                "order_status": "delivered",
                "total": Decimal("900.00"),
                "currency": "INR",
                "delivered_at": now,
                "window_days": 30,
                "return_deadline_date": datetime(2027, 1, 13, tzinfo=UTC).date(),
                "auto_approval_limit": Decimal("500.00"),
                "requires_admin_approval": True,
            }
        ),
    )
    ret_payload, _, _ = asyncio.run(
        chat_tools.check_return_policy(
            AsyncMock(),
            uuid4(),
            schema.OrderLookup(selector=schema.ByID(by="id", id=str(oid))),
            {},
            None,
        )
    )
    ret_resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.CHECK_RETURN_POLICY,
        result=schema.Success[schema.ReturnPolicy](outcome="ok", payload=ret_payload),
        evidence=chat_tools.Evidence(orders=(oid,)),
    )
    ret_reply = chat_synthesis.deterministic_fallback(ret_resp, "Is this order eligible for return?")
    assert "eligible for a whole-order return" in ret_reply
    assert "30-day return window" in ret_reply

    # 7. Refund status
    refund_payload = schema.RefundStatus(
        order_id=oid,
        order_status="cancelled",
        payment_status="succeeded",
        has_refund_decision=True,
        refund_amount=Decimal("900.00"),
        currency="INR",
        disposition="pending_review",
        settlement="pending_settlement",
        escalation_status="open",
        source_type="order_cancellation",
    )
    refund_resp = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_REFUND_STATUS,
        result=schema.Success[schema.RefundStatus](outcome="ok", payload=refund_payload),
        evidence=chat_tools.Evidence(orders=(oid,)),
    )
    refund_reply = chat_synthesis.deterministic_fallback(refund_resp, "What is the refund status for this order?")
    assert "awaiting administrator approval" in refund_reply
    assert "₹900" in refund_reply


def test_ma01_http_post_messages_forwards_order_id_new_and_replay(monkeypatch):
    from contextlib import asynccontextmanager
    from fastapi.testclient import TestClient
    from app.core.provider_concurrency import ProviderLimiters
    from app.db import get_db
    from app.main import app
    from app.routers import chat as chat_router
    from app.services import chat as chat_service, rag as rag_service

    conv_id = uuid4()
    user_id = uuid4()
    order_id = uuid4()
    client_msg_id = uuid4()
    seen_prepared_order_ids: list = []

    class _FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeConn:
        def cursor(self):
            return _FakeCursor()

        @asynccontextmanager
        async def transaction(self):
            yield

    class _FakePool:
        @asynccontextmanager
        async def connection(self):
            yield _FakeConn()

    class _FakeLease:
        durable = None

        async def release(self):
            return None

    async def _fake_stream_chat(pool, *args, prepared, **kwargs):
        seen_prepared_order_ids.append(prepared.order_id)
        await prepared.lease.release()
        yield chat_service.sse_event("done", {"conversation_id": str(conv_id)})

    state = {"calls": 0}

    async def _fake_get_by_cid(cursor, *, conversation_id, client_message_id):
        state["calls"] += 1
        if state["calls"] == 1:
            return None
        return {"id": uuid4(), "content": "What did I pay for this order?"}

    monkeypatch.setattr(chat_service.conversations_repository, "create_if_absent", AsyncMock(return_value=True))
    monkeypatch.setattr(
        chat_service.conversations_repository,
        "get_conversation",
        AsyncMock(return_value={"id": conv_id, "user_id": user_id}),
    )
    monkeypatch.setattr(
        chat_service,
        "build_customer_request_context",
        AsyncMock(return_value=SimpleNamespace(customer_id=user_id)),
    )
    monkeypatch.setattr(chat_service.messages_repository, "get_by_client_message_id", _fake_get_by_cid)
    monkeypatch.setattr(
        chat_service.messages_repository,
        "insert_user_message",
        AsyncMock(return_value={"id": uuid4(), "content": "What did I pay for this order?"}),
    )
    monkeypatch.setattr(chat_service.messages_repository, "get_owned_reply", AsyncMock(return_value={"id": uuid4()}))
    monkeypatch.setattr(chat_service.durable_admission, "admit", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_service.durable_admission, "acquire", AsyncMock(return_value=object()))
    monkeypatch.setattr(chat_service.conversations_repository, "touch", AsyncMock(return_value=1))
    monkeypatch.setattr(chat_router, "admit_attempt", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_router.chat_service, "stream_chat", _fake_stream_chat)
    monkeypatch.setattr(
        chat_service,
        "get_chat_admission",
        lambda: SimpleNamespace(acquire=AsyncMock(return_value=_FakeLease())),
    )

    app.dependency_overrides[chat_router.customer_access] = lambda: {"id": str(user_id), "role": "customer"}
    app.dependency_overrides[get_db] = lambda: _FakePool()
    app.dependency_overrides[chat_router.get_provider_limiters] = lambda: SimpleNamespace()
    app.dependency_overrides[chat_router.get_chat_graph] = lambda: object()
    app.dependency_overrides[rag_service.get_query_embedding_provider] = lambda: object()
    app.dependency_overrides[rag_service.get_generation_provider] = lambda: object()

    try:
        client = TestClient(app)
        body = {
            "client_message_id": str(client_msg_id),
            "message": "What did I pay for this order?",
            "order_id": str(order_id),
        }
        r1 = client.post(f"/conversations/{conv_id}/messages", json=body)
        r2 = client.post(f"/conversations/{conv_id}/messages", json=body)
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert seen_prepared_order_ids == [order_id, order_id]
    finally:
        for dep in (
            chat_router.customer_access,
            get_db,
            chat_router.get_provider_limiters,
            chat_router.get_chat_graph,
            rag_service.get_query_embedding_provider,
            rag_service.get_generation_provider,
        ):
            app.dependency_overrides.pop(dep, None)
