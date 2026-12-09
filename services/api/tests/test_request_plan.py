import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas import chat_tools as tools
from app.schemas.request_plan import (
    EXECUTABLE_CHAT_OPERATIONS,
    OPERATION_CONTRACTS,
    EmptyParameters,
    EntityTarget,
    RequestPlan,
    TicketLookupParams,
)


SAMPLE_UUID = "11111111-2222-3333-4444-555555555555"


def test_valid_product_search_and_selected_product_stock_price():
    search = RequestPlan.model_validate({
        "intent": "product",
        "operation": "search_products",
        "entity": {"type": "product", "selector": "none"},
        "requested_fields": ["name", "price", "stock"],
        "parameters": {"query": "jacket", "limit": 5, "offset": 0},
    })
    assert isinstance(search.parameters, tools.ProductSearch)
    assert search.to_tool_arguments() == tools.ProductSearch(query="jacket", limit=5, offset=0)

    selected = RequestPlan.model_validate({
        "intent": "product",
        "operation": "search_products",
        "entity": {"type": "product", "selector": "active"},
        "requested_fields": ["price", "stock", "availability"],
        "parameters": {},
        "follow_up_to_previous": True,
    })
    assert selected.entity.selector == "active"
    assert selected.requested_fields == ["price", "stock", "availability"]


def test_valid_order_list_and_lookups():
    listed = RequestPlan.model_validate({
        "intent": "order",
        "operation": "list_orders",
        "entity": {"type": "order", "selector": "none"},
        "parameters": {"status": "delivered", "limit": 4},
    })
    assert listed.to_tool_arguments() == tools.OrderList(status="delivered", limit=4)

    explicit = RequestPlan.model_validate({
        "intent": "order",
        "operation": "get_order",
        "entity": {"type": "order", "selector": "id", "id": SAMPLE_UUID},
        "requested_fields": ["status", "items"],
    })
    assert explicit.to_tool_arguments() == tools.OrderLookup(
        selector=tools.ByID(by="id", id=SAMPLE_UUID)
    )

    latest = RequestPlan.model_validate({
        "intent": "order",
        "operation": "get_order",
        "entity": {"type": "order", "selector": "latest"},
        "requested_fields": ["total"],
        "follow_up_to_previous": True,
    })
    assert latest.to_tool_arguments() == tools.OrderLookup(selector=tools.Latest(by="latest"))

    active = RequestPlan.model_validate({
        "intent": "order",
        "operation": "get_order",
        "entity": {"type": "order", "selector": "active"},
        "requested_fields": ["status"],
        "follow_up_to_previous": True,
    })
    assert active.entity.selector == "active"

    ref = RequestPlan.model_validate({
        "intent": "order",
        "operation": "get_order",
        "entity": {"type": "order", "selector": "reference", "position": 2},
        "follow_up_to_previous": True,
    })
    assert ref.to_tool_arguments() == tools.OrderLookup(
        selector=tools.Reference(by="reference", position=2)
    )


def test_valid_ticket_list_lookup_and_refund_reads():
    tickets = RequestPlan.model_validate({
        "intent": "ticket",
        "operation": "list_tickets",
        "entity": {"type": "ticket", "selector": "none"},
        "parameters": {"status": "open", "limit": 3},
    })
    assert tickets.to_tool_arguments() == tools.TicketList(status="open", limit=3)

    ticket = RequestPlan.model_validate({
        "intent": "ticket",
        "operation": "get_ticket",
        "entity": {"type": "ticket", "selector": "sole_open"},
        "parameters": {"include_messages": True},
    })
    assert isinstance(ticket.parameters, TicketLookupParams)
    assert ticket.to_tool_arguments() == tools.TicketLookup(
        selector=tools.SoleOpen(by="sole_open"), include_messages=True
    )

    policy = RequestPlan.model_validate({
        "intent": "refund",
        "operation": "check_return_policy",
        "entity": {"type": "order", "selector": "latest"},
        "requested_fields": ["eligibility", "return_window"],
    })
    assert policy.to_tool_arguments() == tools.OrderLookup(selector=tools.Latest(by="latest"))

    basis = RequestPlan.model_validate({
        "intent": "refund",
        "operation": "calculate_refund",
        "entity": {"type": "order", "selector": "id", "id": SAMPLE_UUID},
        "requested_fields": ["refund_amount"],
    })
    assert basis.to_tool_arguments() == tools.OrderLookup(
        selector=tools.ByID(by="id", id=SAMPLE_UUID)
    )


def test_valid_knowledge_chitchat_clarify_and_unsupported():
    knowledge = RequestPlan.model_validate({
        "intent": "knowledge",
        "operation": "rag_query",
        "follow_up_to_previous": True,
    })
    assert isinstance(knowledge.parameters, EmptyParameters)

    chitchat = RequestPlan.model_validate({
        "intent": "chitchat",
        "operation": "chitchat",
    })
    assert chitchat.entity.selector == "none"

    clarify = RequestPlan.model_validate({
        "intent": "order",
        "operation": "clarify",
        "entity": {"type": "order", "selector": "none"},
        "missing_fields": ["order_id"],
        "ambiguity_reason": "multiple_orders",
    })
    assert clarify.operation == "clarify"

    unsupported = RequestPlan.model_validate({
        "intent": "order",
        "operation": "unsupported",
        "entity": {"type": "order", "selector": "latest"},
        "unsupported_reason": "unavailable_order_fact",
    })
    assert unsupported.operation == "unsupported"


@pytest.mark.parametrize("payload", [
    # Unknown intent / operation / arbitrary tool names
    {"intent": "admin", "operation": "chitchat"},
    {"intent": "order", "operation": "execute_sql"},
    {"intent": "order", "operation": "fulfill_order", "entity": {"type": "order", "selector": "latest"}},
    {"intent": "refund", "operation": "settle_refund", "entity": {"type": "order", "selector": "latest"}},
    {"intent": "ticket", "operation": "resolve_ticket", "entity": {"type": "ticket", "selector": "latest"}},
    # Invalid intent/operation combinations
    {"intent": "order", "operation": "list_tickets"},
    {"intent": "refund", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}},
    {"intent": "knowledge", "operation": "rag_query", "entity": {"type": "order", "selector": "latest"}},
    # Unexpected fields & untrusted authority / identity / money / approval claims
    {"intent": "chitchat", "operation": "chitchat", "extra": "nope"},
    {"intent": "chitchat", "operation": "chitchat", "customer_id": SAMPLE_UUID},
    {"intent": "chitchat", "operation": "chitchat", "user_id": SAMPLE_UUID},
    {"intent": "chitchat", "operation": "chitchat", "role": "admin"},
    {"intent": "chitchat", "operation": "chitchat", "permissions": ["*"]},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "approved": True},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "confirmed": True},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "execution_result": "ok"},
    {"intent": "refund", "operation": "calculate_refund", "entity": {"type": "order", "selector": "latest"}, "refund_amount": "50.00"},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "total": "0.00"},
    {"intent": "order", "operation": "list_orders", "parameters": {"customer_id": SAMPLE_UUID}},
    # Invalid identifiers, selectors, and conflicting entity references
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "id", "id": "not-a-uuid"}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "id", "id": "00000000000000000000000000000000"}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "id"}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest", "id": SAMPLE_UUID}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "id", "id": SAMPLE_UUID, "position": 1}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "sole_open"}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "none"}},
    # Invalid quantities / limits / offsets / positions
    {"intent": "order", "operation": "list_orders", "parameters": {"limit": 0}},
    {"intent": "order", "operation": "list_orders", "parameters": {"limit": 11}},
    {"intent": "order", "operation": "list_orders", "parameters": {"limit": True}},
    {"intent": "order", "operation": "list_orders", "parameters": {"offset": -1}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "reference", "position": 11}},
    {"intent": "purchase", "operation": "prepare_order", "entity": {"type": "product", "selector": "id", "id": SAMPLE_UUID}, "parameters": {"quantity": 0}},
    {"intent": "purchase", "operation": "prepare_order", "entity": {"type": "product", "selector": "id", "id": SAMPLE_UUID}, "parameters": {"quantity": 1001}},
    # Missing required arguments or invalid clarification/unsupported combinations
    {"intent": "clarify", "operation": "clarify"},
    {"intent": "unsupported", "operation": "unsupported"},
    {"intent": "refund", "operation": "initiate_return", "entity": {"type": "order", "selector": "latest"}, "parameters": {}},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "missing_fields": ["order_id"]},
    {"intent": "order", "operation": "get_order", "entity": {"type": "order", "selector": "latest"}, "unsupported_reason": "out_of_scope"},
])
def test_invalid_plans_are_rejected(payload):
    with pytest.raises(ValidationError):
        RequestPlan.model_validate(payload)


def test_future_mutations_remain_non_executable_in_chat():
    for op in ("create_ticket", "cancel_order", "initiate_return", "simulate_payment", "prepare_order", "get_refund_status"):
        assert op in OPERATION_CONTRACTS
        assert op not in EXECUTABLE_CHAT_OPERATIONS
        assert OPERATION_CONTRACTS[op].executable_in_chat is False


def test_round_trip_json_and_schema_forbids_additional_properties():
    plan = RequestPlan.model_validate({
        "intent": "order",
        "operation": "get_order",
        "entity": {"type": "order", "selector": "id", "id": str(uuid4())},
        "requested_fields": ["total", "status"],
        "follow_up_to_previous": True,
    })
    raw = plan.model_dump_json()
    reloaded = RequestPlan.model_validate_json(raw)
    assert reloaded == plan

    schema = RequestPlan.model_json_schema()
    assert schema["additionalProperties"] is False
    for definition in schema.get("$defs", {}).values():
        if definition.get("type") == "object":
            assert definition.get("additionalProperties") is False


def test_entity_target_rejects_invalid_selector_combinations():
    with pytest.raises(ValidationError):
        EntityTarget(type="none", selector="latest")
    with pytest.raises(ValidationError):
        EntityTarget(type="order", selector="reference", id=SAMPLE_UUID)
