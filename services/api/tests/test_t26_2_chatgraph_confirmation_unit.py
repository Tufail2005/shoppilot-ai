"""Phase 26 (T-26.2) offline unit tests for ChatGraph confirmation integration."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.provider_concurrency import ProviderLimiters
from app.schemas.chat import ChatMessageIn, ConfirmationActionIn
from app.services import ai_context, chat_graph, confirmations, plan_resolver
from app.services.ai_context import AIContext, AIExecutionMode
from app.services.conversation_memory import MemoryWork


def _make_auth(customer_id: uuid.UUID, conversation_id: uuid.UUID) -> AIContext:
    return AIContext(
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        customer_id=customer_id,
        ticket_id=None,
        conversation_id=conversation_id,
        capabilities=ai_context._MODE_CAPABILITIES[AIExecutionMode.CUSTOMER_REQUEST],
        correlation_id="test-t26-2-unit",
    )


def test_confirmation_action_schema_strict_validation():
    cid = uuid.uuid4()
    oid = uuid.uuid4()
    msg = ChatMessageIn(
        client_message_id=uuid.uuid4(),
        message="Confirm",
        confirmation=ConfirmationActionIn(
            confirmation_id=cid,
            decision="confirm",
            operation_type="cancel_order",
            target_resource_id=oid,
            parameters={"order_id": str(oid), "reason": "Changed mind"},
        ),
    )
    assert msg.confirmation is not None
    assert msg.confirmation.confirmation_id == cid

    with pytest.raises(ValidationError):
        ConfirmationActionIn(
            confirmation_id=cid,
            decision="confirm",
            operation_type="simulate_payment",  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError):
        ConfirmationActionIn(
            confirmation_id=cid,
            decision="confirm",
            extra_field="nope",  # type: ignore[call-arg]
        )


def test_classify_confirmation_reply_handles_confirm_reject_ambiguous_and_unrelated():
    active_cancel = {"operation_type": "cancel_order"}
    for phrase in ("Yes", "Yes, cancel it", "yes cancel my order", "confirm cancellation", "ok", "go ahead"):
        assert chat_graph.classify_confirmation_reply(phrase, active_cancel) == "confirm", phrase

    for phrase in ("No", "no thanks", "nope", "never mind", "don't cancel it", "stop", "keep it"):
        assert chat_graph.classify_confirmation_reply(phrase, active_cancel) == "reject", phrase

    for phrase in (
        "Yes, if the refund is instant",
        "Yes, unless it already shipped",
        "Yes, but change the reason to damaged",
        "Yes, no wait",
        "Yes, return it instead",
        "Yes, create a ticket",
        "Maybe, ok",
    ):
        assert chat_graph.classify_confirmation_reply(phrase, active_cancel) == "ambiguous", phrase

    assert chat_graph.classify_confirmation_reply("What is my order total?", active_cancel) == "unrelated"


def test_order_state_version_tracks_status_return_and_financial_state():
    base = {
        "status": "pending",
        "total": Decimal("499.00"),
        "currency": "INR",
        "stock_restored_at": None,
        "has_active_return": False,
        "latest_payment_status": "none",
        "refund_state": "none",
    }
    v_pending = confirmations.compute_order_state_version(base)
    v_confirmed = confirmations.compute_order_state_version({**base, "status": "confirmed", "latest_payment_status": "succeeded"})
    v_processing = confirmations.compute_order_state_version({**base, "status": "processing", "latest_payment_status": "succeeded"})
    v_return = confirmations.compute_order_state_version({**base, "status": "delivered", "has_active_return": True})
    v_refund = confirmations.compute_order_state_version({**base, "status": "confirmed", "refund_state": "internally_approved:settled"})

    versions = {v_pending, v_confirmed, v_processing, v_return, v_refund}
    assert len(versions) == 5


def test_production_defaults_keep_mutations_and_ai_payment_disabled():
    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    ctx = _make_auth(customer_id, conversation_id)
    res_ctx = plan_resolver.PlanResolutionContext(question="Cancel my latest order")

    for op, intent, entity_type, params in (
        ("cancel_order", "order", "order", {"reason": "Changed mind"}),
        ("create_ticket", "ticket", "none", {"subject": "Help"}),
        ("simulate_payment", "payment", "order", {}),
    ):
        plan = plan_resolver.RequestPlan.model_validate(
            {
                "intent": intent,
                "operation": op,
                "entity": {"type": entity_type, "selector": "latest" if entity_type == "order" else "none"},
                "parameters": params,
            }
        )
        # Even if simulate_payment were ever passed in enabled_confirmation_operations, it stays fail-closed.
        res = asyncio.run(
            plan_resolver.validate_and_resolve(
                None,  # type: ignore[arg-type]
                plan=plan,
                context=ctx,
                resolution_context=res_ctx,
                enabled_confirmation_operations=frozenset({"simulate_payment"}),
            )
        )
        assert res.status == "unsupported"
        assert res.unsupported_reason == "mutation_not_enabled"


def test_ambiguous_consent_routes_to_clarify_with_zero_llm_calls(monkeypatch):
    async def _fail_planner(*args, **kwargs):
        raise AssertionError("Planner must not be called for ambiguous confirmation reply")

    monkeypatch.setattr(chat_graph.structured_planner, "plan_request", _fail_planner)
    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    execution = chat_graph.Execution(
        pool=None,
        embedding_provider=None,
        scope={"customer": customer_id, "conversation": conversation_id},
        message_id=uuid.uuid4(),
        work=MemoryWork(
            cutoff=(0, datetime.now(UTC), uuid.uuid4()),
            question="Yes, if the refund is instant",
            deadline_at=9999999999.0,
            limiters=ProviderLimiters(
                embedding_limit=1, generation_limit=1, rag_wait_seconds=1.0, ingestion_wait_seconds=1.0,
            ),
            provider=None,
        ),
        authorization=_make_auth(customer_id, conversation_id),
        active_confirmation={
            "id": uuid.uuid4(),
            "operation_type": "cancel_order",
            "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        },
    )
    runtime = SimpleNamespace(context=execution)
    state = {
        "schema_version": 3,
        "user_message_id": str(execution.message_id),
        "attempt_id": str(uuid.uuid4()),
        "stage": "prepared",
    }
    out = asyncio.run(chat_graph.plan_and_resolve(state, runtime))
    assert out == {"stage": "classified"}
    assert execution.route == "clarify"
    assert execution.confirmation_reply_kind == "ambiguous"

    handled = asyncio.run(chat_graph.handle_clarification(state, runtime))
    assert handled == {"stage": "handled"}
    assert isinstance(execution.response, chat_graph.ResolutionNotice)
    assert "unconditionally" in execution.response.text.lower()
