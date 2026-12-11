"""Offline unit tests for T-26.5 confirmed AI-assisted ticket creation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import uuid

import pytest

from app.schemas.request_plan import CreateTicketParams, EntityTarget, RequestPlan
from app.services import (
    chat_graph,
    chat_tools,
    confirmations as confirmations_service,
    plan_resolver,
    tickets as tickets_service,
)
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


def test_default_confirmation_registry_enables_create_ticket_with_verifier():
    assert "create_ticket" in chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS
    assert "create_ticket" in chat_graph.DEFAULT_CONFIRMATION_HANDLERS
    assert "create_ticket" in chat_graph.DEFAULT_CONFIRMATION_RECEIPT_VERIFIERS
    assert "create_ticket" in PLANNER_INSTRUCTION
    assert "confirmation-gated" in PLANNER_INSTRUCTION


def test_issue_matching_prevents_same_issue_allows_unrelated():
    assert tickets_service._issues_match(
        "Order arrived damaged",
        "The box was crushed on arrival",
        "My parcel arrived damaged",
        "My parcel arrived damaged",
    )
    assert tickets_service._issues_match(
        "Wrong product delivered",
        "I got a different item",
        "I received the wrong product",
        "I received the wrong product",
    )
    assert not tickets_service._issues_match(
        "Order arrived damaged",
        "The box was crushed",
        "I need help with my payment",
        "Charged twice on my card",
    )
    assert not tickets_service._issues_match(
        "Wrong product received",
        "Sent blue instead of red",
        "Package arrived late",
        "Delivery delayed by 5 days",
    )


def test_plan_resolver_create_ticket_clarifies_missing_subject():
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    plan = RequestPlan(
        intent="ticket",
        operation="create_ticket",
        entity=EntityTarget(type="none", selector="none"),
        parameters=CreateTicketParams(),
    )
    res_ctx = plan_resolver.PlanResolutionContext(
        question="Create a support ticket.",
    )
    result = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=_customer_context(cust, conv),
            resolution_context=res_ctx,
            enabled_confirmation_operations=chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS,
        )
    )
    assert result.status == "clarify"
    assert "ticket_subject" in result.missing_fields


def test_plan_resolver_create_ticket_detects_existing_open_ticket(monkeypatch):
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    order_id = uuid.uuid4()
    existing_id = uuid.uuid4()

    async def _fake_load_prev(_cursor, _ctx, _res_ctx):
        return None

    async def _fake_resolve_target(_cursor, **_kwargs):
        return order_id, None

    async def _fake_find_dup(_cursor, **_kwargs):
        return {
            "id": existing_id,
            "customer_id": cust,
            "order_id": order_id,
            "subject": "Order arrived damaged",
            "status": "open",
        }

    monkeypatch.setattr(plan_resolver, "_load_previous_reference", _fake_load_prev)
    monkeypatch.setattr(plan_resolver, "_resolve_entity_target", _fake_resolve_target)
    monkeypatch.setattr(tickets_service, "find_matching_open_ticket", _fake_find_dup)

    plan = RequestPlan(
        intent="ticket",
        operation="create_ticket",
        entity=EntityTarget(type="order", selector="latest"),
        parameters=CreateTicketParams(
            subject="My parcel arrived damaged",
            description="My parcel arrived damaged",
        ),
    )
    res_ctx = plan_resolver.PlanResolutionContext(
        question="My order arrived damaged",
    )
    result = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=_customer_context(cust, conv),
            resolution_context=res_ctx,
            enabled_confirmation_operations=chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS,
        )
    )
    assert result.status == "resource_unavailable"
    assert str(existing_id) in (result.message or "")


def test_plan_resolver_create_ticket_prepares_proposal_with_order(monkeypatch):
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    order_id = uuid.uuid4()

    async def _fake_load_prev(_cursor, _ctx, _res_ctx):
        return None

    async def _fake_resolve_target(_cursor, **_kwargs):
        return order_id, None

    async def _fake_find_dup(_cursor, **_kwargs):
        return None

    monkeypatch.setattr(plan_resolver, "_load_previous_reference", _fake_load_prev)
    monkeypatch.setattr(plan_resolver, "_resolve_entity_target", _fake_resolve_target)
    monkeypatch.setattr(tickets_service, "find_matching_open_ticket", _fake_find_dup)

    plan = RequestPlan(
        intent="ticket",
        operation="create_ticket",
        entity=EntityTarget(type="order", selector="latest"),
        parameters=CreateTicketParams(
            subject="Received wrong product",
            description="I received the wrong product in my latest order",
        ),
    )
    res_ctx = plan_resolver.PlanResolutionContext(
        question="I received the wrong product",
    )
    result = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=_customer_context(cust, conv),
            resolution_context=res_ctx,
            enabled_confirmation_operations=chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS,
        )
    )
    assert result.status == "prepare_confirmation"
    assert isinstance(result.execution, plan_resolver.ResolvedConfirmationProposal)
    assert result.execution.operation_type == "create_ticket"
    assert result.execution.target_resource_id is None
    assert result.execution.parameters["order_id"] == str(order_id)
    assert result.execution.display_details["subject"] == "Received wrong product"
    assert result.execution.display_details["assigned_to_type"] == "ai"


def test_verify_created_ticket_receipt_validates_all_fields(monkeypatch):
    cust = uuid.uuid4()
    order_id = uuid.uuid4()
    ticket_id = uuid.uuid4()
    req_id = uuid.uuid4()
    fp = tickets_service.creation_fingerprint("Order arrived damaged", "Box crushed", order_id)

    async def _fake_get_attempt(_cursor, *, customer_id, client_request_id):
        assert customer_id == cust
        assert client_request_id == req_id
        return {
            "id": ticket_id,
            "customer_id": cust,
            "order_id": order_id,
            "subject": "Order arrived damaged",
            "status": "open",
            "priority": "medium",
            "assigned_to_type": "ai",
            "creation_fingerprint": fp,
        }

    async def _fake_scheduled(_cursor, customer_id, tid):
        return customer_id == cust and tid == ticket_id

    monkeypatch.setattr(chat_tools.ticket_rows, "get_creation_attempt", _fake_get_attempt)
    monkeypatch.setattr(chat_tools.ticket_jobs, "creation_scheduled", _fake_scheduled)

    verified_row = {
        "customer_id": cust,
        "client_request_id": req_id,
        "parameters_json": {
            "subject": "Order arrived damaged",
            "body": "Box crushed",
            "order_id": str(order_id),
        },
    }
    receipt = asyncio.run(chat_tools.verify_created_ticket_receipt(object(), verified_row))
    assert receipt is not None
    assert receipt["ticket_id"] == str(ticket_id)
    assert receipt["order_id"] == str(order_id)
    assert receipt["assigned_to_type"] == "ai"

    # Format check
    text = chat_graph._format_verified_receipt(
        {
            "id": uuid.uuid4(),
            "operation_type": "create_ticket",
            "client_request_id": req_id,
            "domain_receipt": receipt,
        }
    )
    assert str(ticket_id) in text
    assert f"/tickets/{ticket_id}" in text
    assert "assigned to AI support" in text

    # Missing schedule fails verification
    async def _not_scheduled(_cursor, _customer_id, _tid):
        return False

    monkeypatch.setattr(chat_tools.ticket_jobs, "creation_scheduled", _not_scheduled)
    assert asyncio.run(chat_tools.verify_created_ticket_receipt(object(), verified_row)) is None
