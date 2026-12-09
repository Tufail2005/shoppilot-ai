import asyncio
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from psycopg import OperationalError

from app.schemas import chat_tools as tool_schema
from app.schemas.request_plan import RequestPlan
from app.services import chat_intent, chat_tools, plan_resolver
from app.services.ai_context import AICapability, AIContext, AIExecutionMode
from app.services.plan_resolver import (
    PlanResolutionContext,
    PlanResolutionResult,
    ResolvedChitchatExecution,
    ResolvedRagExecution,
    ResolvedToolExecution,
    validate_and_resolve,
)


CUSTOMER_ID = UUID("11111111-1111-1111-1111-111111111111")
OTHER_CUSTOMER_ID = UUID("22222222-2222-2222-2222-222222222222")
CONVERSATION_ID = UUID("33333333-3333-3333-3333-333333333333")
PRODUCT_ID = UUID("44444444-4444-4444-4444-444444444444")
PRODUCT_ID_2 = UUID("55555555-5555-5555-5555-555555555555")
ORDER_ID = UUID("66666666-6666-6666-6666-666666666666")
ORDER_ID_2 = UUID("77777777-7777-7777-7777-777777777777")
FOREIGN_ORDER_ID = UUID("88888888-8888-8888-8888-888888888888")
TICKET_ID = UUID("99999999-9999-9999-9999-999999999999")
TICKET_ID_2 = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
FOREIGN_TICKET_ID = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
INVENTED_ID = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")


class _StubCursor:
    def __init__(self):
        self.writes = 0

    async def execute(self, *_args, **_kwargs):
        raise AssertionError("Raw SQL should not be called directly in offline unit tests")


def _context(
    *,
    customer_id: UUID = CUSTOMER_ID,
    capabilities: frozenset[AICapability] | None = None,
) -> AIContext:
    default_caps = frozenset(
        {
            AICapability.READ_ORDER,
            AICapability.SEARCH_PRODUCTS,
            AICapability.READ_TICKET,
            AICapability.CREATE_TICKET,
            AICapability.READ_PUBLIC_KNOWLEDGE,
            AICapability.REQUEST_CLARIFICATION,
            AICapability.PROPOSE_RESOLUTION,
            AICapability.REQUEST_ADMIN_REVIEW,
        }
    )
    return AIContext(
        customer_id=customer_id,
        ticket_id=None,
        conversation_id=CONVERSATION_ID,
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        capabilities=default_caps if capabilities is None else capabilities,
        correlation_id="req-test-1",
    )


def _patch_repos(
    monkeypatch,
    *,
    role: str | None = "customer",
    products_by_id: dict[UUID, dict] | None = None,
    orders_by_id: dict[UUID, tuple[UUID, dict]] | None = None,
    tickets_by_id: dict[UUID, tuple[UUID, dict]] | None = None,
    customer_orders: list[dict] | None = None,
    customer_tickets: list[dict] | None = None,
    prev_ref: tuple[str, list[UUID]] | None = None,
):
    products_map = products_by_id if products_by_id is not None else {
        PRODUCT_ID: {"id": PRODUCT_ID, "sku": "SHOE-01", "name": "Running Shoes", "price": Decimal("499.00")},
        PRODUCT_ID_2: {"id": PRODUCT_ID_2, "sku": "TEE-02", "name": "Cotton T-Shirt", "price": Decimal("299.00")},
    }
    orders_map = orders_by_id if orders_by_id is not None else {
        ORDER_ID: (CUSTOMER_ID, {"id": ORDER_ID, "customer_id": CUSTOMER_ID, "status": "delivered"}),
        ORDER_ID_2: (CUSTOMER_ID, {"id": ORDER_ID_2, "customer_id": CUSTOMER_ID, "status": "shipped"}),
        FOREIGN_ORDER_ID: (OTHER_CUSTOMER_ID, {"id": FOREIGN_ORDER_ID, "customer_id": OTHER_CUSTOMER_ID, "status": "confirmed"}),
    }
    tickets_map = tickets_by_id if tickets_by_id is not None else {
        TICKET_ID: (CUSTOMER_ID, {"id": TICKET_ID, "customer_id": CUSTOMER_ID, "status": "open", "subject": "Help"}),
        TICKET_ID_2: (CUSTOMER_ID, {"id": TICKET_ID_2, "customer_id": CUSTOMER_ID, "status": "open", "subject": "Two"}),
        FOREIGN_TICKET_ID: (OTHER_CUSTOMER_ID, {"id": FOREIGN_TICKET_ID, "customer_id": OTHER_CUSTOMER_ID, "status": "open", "subject": "Other"}),
    }

    async def fake_commerce_owner(_cursor, *, user_id, customer_view, include_customer_label=False):
        if role is None:
            raise HTTPException(403, "User profile not found")
        if role == "customer" and not include_customer_label:
            return user_id
        raise HTTPException(403, "Insufficient permissions")

    async def fake_assert_order(_cursor, *, user_id, order_id, customer_view=False):
        await fake_commerce_owner(_cursor, user_id=user_id, customer_view=customer_view)
        entry = orders_map.get(order_id)
        if entry is None or entry[0] != user_id:
            raise HTTPException(404, "Order not found")
        return entry[1]

    async def fake_get_ticket(_cursor, *, user_id, ticket_id, customer_view=False, summary_only=False):
        await fake_commerce_owner(_cursor, user_id=user_id, customer_view=customer_view)
        entry = tickets_map.get(ticket_id)
        if entry is None or entry[0] != user_id:
            raise HTTPException(404, "Ticket not found")
        return entry[1]

    async def fake_get_product(_cursor, *, product_id):
        return products_map.get(product_id)

    async def fake_order_page(_cursor, *, customer_id, status, limit, offset):
        rows = customer_orders if customer_orders is not None else [
            row for owner, row in orders_map.values() if owner == customer_id
        ]
        if status is not None:
            rows = [r for r in rows if r["status"] == status]
        return rows[offset : offset + limit]

    async def fake_ticket_page(_cursor, *, customer_id, status, limit, offset):
        rows = customer_tickets if customer_tickets is not None else [
            row for owner, row in tickets_map.values() if owner == customer_id
        ]
        if status is not None:
            rows = [r for r in rows if r["status"] == status]
        return rows[offset : offset + limit]

    async def fake_prev_ref(_cursor, _scope, _cutoff):
        return prev_ref

    monkeypatch.setattr(plan_resolver.ownership, "commerce_owner", fake_commerce_owner)
    monkeypatch.setattr(plan_resolver.ownership, "assert_can_access_order", fake_assert_order)
    monkeypatch.setattr(plan_resolver.tickets, "get_ticket", fake_get_ticket)
    monkeypatch.setattr(plan_resolver.products, "get_product_by_id", fake_get_product)
    monkeypatch.setattr(plan_resolver.order_rows, "list_customer_page", fake_order_page)
    monkeypatch.setattr(plan_resolver.ticket_rows, "list_customer_page", fake_ticket_page)
    monkeypatch.setattr(plan_resolver.conversation_memory, "previous_business_reference", fake_prev_ref)


def _run(plan_data: dict, question: str, *, context: AIContext | None = None, res_ctx: PlanResolutionContext | None = None) -> PlanResolutionResult:
    plan = RequestPlan.model_validate(plan_data)
    return asyncio.run(
        validate_and_resolve(
            _StubCursor(),
            plan=plan,
            context=context or _context(),
            resolution_context=res_ctx or PlanResolutionContext(question=question),
        )
    )


# ---------------------------------------------------------------------------
# 1. Successful resolution
# ---------------------------------------------------------------------------


def test_resolve_explicit_product_id(monkeypatch):
    _patch_repos(monkeypatch)
    res = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "id", "id": str(PRODUCT_ID)},
            "requested_fields": ["price", "stock"],
            "parameters": {"limit": 1},
        },
        question=f"How much is product {PRODUCT_ID}?",
    )
    assert res.status == "resolved"
    assert isinstance(res.execution, ResolvedToolExecution)
    assert res.execution.tool is chat_tools.Tool.SEARCH_PRODUCTS
    assert res.execution.resolved_entity_id == PRODUCT_ID
    assert res.execution.search_flags is not None
    assert res.execution.search_flags.product_id == PRODUCT_ID
    assert res.execution.arguments == tool_schema.ProductSearch(limit=1)


def test_resolve_grounded_sku_lookup(monkeypatch):
    _patch_repos(monkeypatch)
    res = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "requested_fields": ["price", "stock"],
            "parameters": {"query": "shoe-01"},
        },
        question="What is the price of sku: SHOE-01?",
    )
    assert res.status == "resolved"
    assert isinstance(res.execution, ResolvedToolExecution)
    assert res.execution.search_flags is not None
    assert res.execution.search_flags.exact_sku is True
    assert res.execution.arguments.query == "shoe-01"


def test_resolve_latest_and_explicit_customer_order(monkeypatch):
    _patch_repos(monkeypatch)
    latest_res = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "latest"},
            "requested_fields": ["total"],
        },
        question="What was the total of my last purchase?",
    )
    assert latest_res.status == "resolved"
    assert isinstance(latest_res.execution, ResolvedToolExecution)
    assert latest_res.execution.tool is chat_tools.Tool.GET_ORDER
    assert latest_res.execution.resolved_entity_id == ORDER_ID
    assert latest_res.execution.arguments == tool_schema.OrderLookup(
        selector=tool_schema.ByID(by="id", id=str(ORDER_ID))
    )

    explicit_res = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "id", "id": str(ORDER_ID_2)},
            "requested_fields": ["status"],
        },
        question=f"Check status of order {ORDER_ID_2}",
    )
    assert explicit_res.status == "resolved"
    assert explicit_res.execution.resolved_entity_id == ORDER_ID_2


def test_resolve_active_product_and_active_order(monkeypatch):
    _patch_repos(monkeypatch)
    prod_res = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "active"},
            "requested_fields": ["price"],
            "parameters": {"limit": 1},
            "follow_up_to_previous": True,
        },
        question="How much does it cost?",
        res_ctx=PlanResolutionContext(question="How much does it cost?", selected_product_id=PRODUCT_ID),
    )
    assert prod_res.status == "resolved"
    assert prod_res.execution.resolved_entity_id == PRODUCT_ID

    order_res = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "active"},
            "requested_fields": ["status"],
            "follow_up_to_previous": True,
        },
        question="What is its status?",
        res_ctx=PlanResolutionContext(question="What is its status?", active_order_id=ORDER_ID_2),
    )
    assert order_res.status == "resolved"
    assert order_res.execution.resolved_entity_id == ORDER_ID_2


def test_resolve_positional_product_and_order_reference(monkeypatch):
    _patch_repos(monkeypatch)
    order_res = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "reference", "position": 2},
            "requested_fields": ["items"],
            "follow_up_to_previous": True,
        },
        question="Show me the second one",
        res_ctx=PlanResolutionContext(
            question="Show me the second one",
            previous_reference=("order_list", (ORDER_ID, ORDER_ID_2)),
        ),
    )
    assert order_res.status == "resolved"
    assert order_res.execution.resolved_entity_id == ORDER_ID_2

    prod_res = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "reference", "position": 2},
            "requested_fields": ["price"],
            "parameters": {"limit": 1},
            "follow_up_to_previous": True,
        },
        question="How much is #2?",
        res_ctx=PlanResolutionContext(
            question="How much is #2?",
            previous_reference=("product_list", (PRODUCT_ID, PRODUCT_ID_2)),
        ),
    )
    assert prod_res.status == "resolved"
    assert prod_res.execution.resolved_entity_id == PRODUCT_ID_2


def test_resolve_sole_open_ticket(monkeypatch):
    _patch_repos(
        monkeypatch,
        customer_tickets=[{"id": TICKET_ID, "customer_id": CUSTOMER_ID, "status": "open", "subject": "Help"}],
    )
    res = _run(
        {
            "intent": "ticket",
            "operation": "get_ticket",
            "entity": {"type": "ticket", "selector": "sole_open"},
            "requested_fields": ["status", "subject"],
            "parameters": {"include_messages": False},
        },
        question="What is happening with my open support ticket?",
    )
    assert res.status == "resolved"
    assert res.execution.resolved_entity_id == TICKET_ID
    assert res.execution.arguments == tool_schema.TicketLookup(
        selector=tool_schema.ByID(by="id", id=str(TICKET_ID)),
        include_messages=False,
    )


def test_resolve_valid_product_search_filters_and_decimal_precision(monkeypatch):
    _patch_repos(monkeypatch)
    res = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {
                "query": "running shoes",
                "category": "Footwear",
                "min_price": {"amount": "199.50", "comparison": "gte"},
                "max_price": {"amount": "1000.00", "comparison": "lte"},
                "limit": 3,
            },
        },
        question="Find top 3 footwear running shoes between ₹199.50 and ₹1,000",
    )
    assert res.status == "resolved"
    assert res.execution.arguments.min_price.amount == "199.50"
    assert res.execution.arguments.max_price.amount == "1000.00"
    assert res.execution.arguments.limit == 3


def test_resolve_valid_order_and_ticket_list_parameters(monkeypatch):
    _patch_repos(monkeypatch)
    ord_res = _run(
        {
            "intent": "order",
            "operation": "list_orders",
            "entity": {"type": "order", "selector": "none"},
            "parameters": {"status": "cancelled", "limit": 2, "offset": 0},
        },
        question="Show my 2 canceled orders",
    )
    assert ord_res.status == "resolved"
    assert ord_res.execution.arguments == tool_schema.OrderList(status="cancelled", limit=2, offset=0)

    tkt_res = _run(
        {
            "intent": "ticket",
            "operation": "list_tickets",
            "entity": {"type": "ticket", "selector": "none"},
            "parameters": {"status": "waiting_customer"},
        },
        question="Which tickets are awaiting customer?",
    )
    assert tkt_res.status == "resolved"
    assert tkt_res.execution.arguments == tool_schema.TicketList(status="waiting_customer")


def test_resolve_return_policy_refund_basis_rag_and_chitchat(monkeypatch):
    _patch_repos(monkeypatch)
    pol_res = _run(
        {
            "intent": "refund",
            "operation": "check_return_policy",
            "entity": {"type": "order", "selector": "latest"},
            "requested_fields": ["eligibility", "return_window"],
        },
        question="Is my latest order eligible for return?",
    )
    assert pol_res.status == "resolved"
    assert pol_res.execution.tool is chat_tools.Tool.CHECK_RETURN_POLICY
    assert pol_res.execution.resolved_entity_id == ORDER_ID

    ref_res = _run(
        {
            "intent": "refund",
            "operation": "calculate_refund",
            "entity": {"type": "order", "selector": "id", "id": str(ORDER_ID)},
            "requested_fields": ["refund_amount"],
        },
        question=f"How much refund can I get for order {ORDER_ID}?",
    )
    assert ref_res.status == "resolved"
    assert ref_res.execution.tool is chat_tools.Tool.CALCULATE_REFUND

    rag_res = _run(
        {"intent": "knowledge", "operation": "rag_query"},
        question="What is your return window?",
    )
    assert rag_res.status == "resolved"
    assert isinstance(rag_res.execution, ResolvedRagExecution)

    chat_res = _run(
        {"intent": "chitchat", "operation": "chitchat"},
        question="Hello!",
    )
    assert chat_res.status == "resolved"
    assert isinstance(chat_res.execution, ResolvedChitchatExecution)
    assert chat_res.execution.reply_kind == "greeting"


# ---------------------------------------------------------------------------
# 2. Rejection and clarification
# ---------------------------------------------------------------------------


def test_reject_invented_and_existing_ungrounded_uuid(monkeypatch):
    _patch_repos(monkeypatch)
    for bad_id in (INVENTED_ID, ORDER_ID):
        res = _run(
            {
                "intent": "order",
                "operation": "get_order",
                "entity": {"type": "order", "selector": "id", "id": str(bad_id)},
            },
            question="Show my order",
        )
        assert res.status == "invalid_parameters"
        assert res.execution is None


def test_reject_foreign_customer_order_and_ticket_nondisclosing(monkeypatch):
    _patch_repos(monkeypatch)
    foreign_order = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "id", "id": str(FOREIGN_ORDER_ID)},
        },
        question=f"Show order {FOREIGN_ORDER_ID}",
    )
    missing_order = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "id", "id": str(INVENTED_ID)},
        },
        question=f"Show order {INVENTED_ID}",
    )
    assert foreign_order.status == "resource_unavailable"
    assert missing_order.status == "resource_unavailable"
    assert foreign_order.message == missing_order.message == chat_tools.RESOURCE_UNAVAILABLE

    foreign_ticket = _run(
        {
            "intent": "ticket",
            "operation": "get_ticket",
            "entity": {"type": "ticket", "selector": "id", "id": str(FOREIGN_TICKET_ID)},
            "parameters": {},
        },
        question=f"Show ticket {FOREIGN_TICKET_ID}",
    )
    assert foreign_ticket.status == "resource_unavailable"
    assert foreign_ticket.message == chat_tools.RESOURCE_UNAVAILABLE


def test_stale_deleted_and_wrong_entity_type_references(monkeypatch):
    _patch_repos(monkeypatch, products_by_id={})
    stale_prod = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "active"},
            "parameters": {"limit": 1},
        },
        question="How much does it cost?",
        res_ctx=PlanResolutionContext(question="How much does it cost?", selected_product_id=PRODUCT_ID),
    )
    assert stale_prod.status == "resource_unavailable"

    # Product reference must not resolve into an order
    wrong_type = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "reference"},
        },
        question="Check that order",
        res_ctx=PlanResolutionContext(
            question="Check that order",
            previous_reference=("product", (PRODUCT_ID,)),
        ),
    )
    assert wrong_type.status == "clarify"
    assert wrong_type.clarification_reason == "unclear_reference"


def test_invalid_position_and_multiple_sole_open_tickets(monkeypatch):
    _patch_repos(monkeypatch)
    bad_pos = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "reference", "position": 5},
        },
        question="Show order #5",
        res_ctx=PlanResolutionContext(
            question="Show order #5",
            previous_reference=("order_list", (ORDER_ID, ORDER_ID_2)),
        ),
    )
    assert bad_pos.status == "clarify"
    assert bad_pos.clarification_reason == "unclear_reference"

    multi_open = _run(
        {
            "intent": "ticket",
            "operation": "get_ticket",
            "entity": {"type": "ticket", "selector": "sole_open"},
            "parameters": {},
        },
        question="Check my open ticket",
    )
    assert multi_open.status == "clarify"
    assert multi_open.clarification_reason == "multiple_tickets"
    assert multi_open.missing_fields == ("ticket_id",)


def test_missing_entity_target_and_invented_filters(monkeypatch):
    _patch_repos(monkeypatch)
    missing_target = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "active"},
            "parameters": {"limit": 1},
        },
        question="How much does it cost?",
    )
    assert missing_target.status == "clarify"
    assert missing_target.missing_fields == ("product_target",)

    # Invented price filter: customer asked for running shoes, planner added min_price=500
    invented_price = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "running shoes", "min_price": {"amount": "500.00", "comparison": "gt"}},
        },
        question="Show me running shoes",
    )
    assert invented_price.status == "invalid_parameters"

    # Invented status filter
    invented_status = _run(
        {
            "intent": "order",
            "operation": "list_orders",
            "entity": {"type": "order", "selector": "none"},
            "parameters": {"status": "cancelled"},
        },
        question="Show my orders",
    )
    assert invented_status.status == "invalid_parameters"

    # Invented pagination
    invented_page = _run(
        {
            "intent": "order",
            "operation": "list_orders",
            "entity": {"type": "order", "selector": "none"},
            "parameters": {"limit": 10, "offset": 5},
        },
        question="Show my orders",
    )
    assert invented_page.status == "invalid_parameters"

    # Ungrounded include_messages
    ungrounded_msgs = _run(
        {
            "intent": "ticket",
            "operation": "get_ticket",
            "entity": {"type": "ticket", "selector": "id", "id": str(TICKET_ID)},
            "parameters": {"include_messages": True},
        },
        question=f"Show ticket {TICKET_ID}",
    )
    assert ungrounded_msgs.status == "invalid_parameters"


@pytest.mark.parametrize(
    ("intent", "operation", "entity", "parameters"),
    [
        ("ticket", "create_ticket", {"type": "none", "selector": "none"}, {"subject": "Damaged item"}),
        ("purchase", "prepare_order", {"type": "product", "selector": "id", "id": str(PRODUCT_ID)}, {"quantity": 1}),
        ("order", "cancel_order", {"type": "order", "selector": "latest"}, {}),
        ("refund", "initiate_return", {"type": "order", "selector": "latest"}, {"reason": "Too small"}),
        ("refund", "get_refund_status", {"type": "order", "selector": "latest"}, {}),
        ("payment", "simulate_payment", {"type": "order", "selector": "latest"}, {}),
    ],
)
def test_disabled_future_mutations_and_unsupported_cannot_execute(
    monkeypatch, intent: str, operation: str, entity: dict, parameters: dict
):
    _patch_repos(monkeypatch)
    res = _run(
        {"intent": intent, "operation": operation, "entity": entity, "parameters": parameters},
        question=f"Please handle {PRODUCT_ID}",
    )
    assert res.status == "unsupported"
    assert res.execution is None

    unsup = _run(
        {"intent": "order", "operation": "unsupported", "unsupported_reason": "unavailable_order_fact"},
        question="What is the tracking number?",
    )
    assert unsup.status == "unsupported"
    assert unsup.unsupported_reason == "unavailable_order_fact"
    assert unsup.execution is None


# ---------------------------------------------------------------------------
# 3. Security & Reliability
# ---------------------------------------------------------------------------


def test_role_and_capability_enforcement_and_ctx_isolation(monkeypatch):
    # Admin or missing role rejected by DB commerce_owner check
    _patch_repos(monkeypatch, role="admin")
    admin_res = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "latest"},
        },
        question="Show my latest order",
    )
    assert admin_res.status == "denied"
    assert admin_res.execution is None

    # Missing AICapability rejected
    _patch_repos(monkeypatch, role="customer")
    no_order_cap = _context(capabilities=frozenset({AICapability.SEARCH_PRODUCTS}))
    cap_res = _run(
        {
            "intent": "order",
            "operation": "list_orders",
            "entity": {"type": "order", "selector": "none"},
            "parameters": {},
        },
        question="Show my orders",
        context=no_order_cap,
    )
    assert cap_res.status == "denied"
    assert cap_res.execution is None

    # Contextual reference to foreign order still blocked by DB ownership
    bypass_res = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "active"},
        },
        question="Show this order",
        res_ctx=PlanResolutionContext(question="Show this order", active_order_id=FOREIGN_ORDER_ID),
    )
    assert bypass_res.status == "resource_unavailable"
    assert bypass_res.execution is None


def test_zero_provider_calls_no_legacy_classifier_and_safe_db_error(monkeypatch):
    _patch_repos(monkeypatch)

    with patch.object(chat_intent, "classify", side_effect=AssertionError("Legacy classifier must not run")):
        res1 = _run(
            {
                "intent": "order",
                "operation": "get_order",
                "entity": {"type": "order", "selector": "latest"},
            },
            question="What did I pay on my last order?",
        )
        res2 = _run(
            {
                "intent": "order",
                "operation": "get_order",
                "entity": {"type": "order", "selector": "latest"},
            },
            question="What did I pay on my last order?",
        )
    assert res1 == res2
    assert res1.status == "resolved"

    async def failing_order_page(*_args, **_kwargs):
        raise OperationalError("connection lost")

    monkeypatch.setattr(plan_resolver.order_rows, "list_customer_page", failing_order_page)
    err_res = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "latest"},
        },
        question="Show my latest order",
    )
    assert err_res.status == "unavailable"
    assert err_res.execution is None


def test_price_bound_direction_ranges_and_quantity_isolation(monkeypatch):
    _patch_repos(monkeypatch)

    # "Shoes under ₹500" must reject min_price=500 and accept max_price=500
    under_as_min = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "min_price": {"amount": "500.00", "comparison": "gte"}},
        },
        question="Shoes under ₹500",
    )
    assert under_as_min.status == "invalid_parameters"
    assert under_as_min.execution is None

    under_as_max = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "max_price": {"amount": "500.00", "comparison": "lt"}},
        },
        question="Shoes under ₹500",
    )
    assert under_as_max.status == "resolved"
    assert under_as_max.execution.arguments.max_price.amount == "500.00"

    # "Shoes above ₹500" must reject max_price=500 and accept min_price=500
    above_as_max = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "max_price": {"amount": "500.00", "comparison": "lte"}},
        },
        question="Shoes above ₹500",
    )
    assert above_as_max.status == "invalid_parameters"
    assert above_as_max.execution is None

    above_as_min = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "min_price": {"amount": "500.00", "comparison": "gt"}},
        },
        question="Shoes above ₹500",
    )
    assert above_as_min.status == "resolved"
    assert above_as_min.execution.arguments.min_price.amount == "500.00"

    # Explicit price range preserves lower/upper bounds and rejects swapped bounds
    range_ok = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {
                "query": "shoes",
                "min_price": {"amount": "500.00", "comparison": "gte"},
                "max_price": {"amount": "1000.00", "comparison": "lte"},
            },
        },
        question="Shoes from ₹500 to ₹1000",
    )
    assert range_ok.status == "resolved"
    assert range_ok.execution.arguments.min_price.amount == "500.00"
    assert range_ok.execution.arguments.max_price.amount == "1000.00"

    swapped_range_single = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "min_price": {"amount": "1000.00", "comparison": "gte"}},
        },
        question="Shoes between ₹500 and ₹1000",
    )
    assert swapped_range_single.status == "invalid_parameters"

    inverted_range = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes"},
        },
        question="Shoes between ₹1000 and ₹500",
    )
    assert inverted_range.status == "invalid_parameters"

    # Quantity and pagination values must not be confused with monetary filters (and vice versa)
    qty_as_price = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "max_price": {"amount": "5.00", "comparison": "lte"}},
        },
        question="Show 5 shoes",
    )
    assert qty_as_price.status == "invalid_parameters"

    page_as_price = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "min_price": {"amount": "10.00", "comparison": "gte"}},
        },
        question="Show shoes limit 10 offset 5",
    )
    assert page_as_price.status == "invalid_parameters"

    price_as_limit = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes", "limit": 8, "max_price": {"amount": "8.00", "comparison": "lt"}},
        },
        question="Shoes under ₹8",
    )
    assert price_as_limit.status == "invalid_parameters"


def test_negated_status_and_ambiguous_filters_produce_safe_clarification(monkeypatch):
    _patch_repos(monkeypatch)

    neg_order_positive = _run(
        {
            "intent": "order",
            "operation": "list_orders",
            "entity": {"type": "order", "selector": "none"},
            "parameters": {"status": "cancelled"},
        },
        question="Show my orders that are not cancelled",
    )
    assert neg_order_positive.status == "invalid_parameters"
    assert neg_order_positive.execution is None

    neg_order_dropped = _run(
        {
            "intent": "order",
            "operation": "list_orders",
            "entity": {"type": "order", "selector": "none"},
            "parameters": {},
        },
        question="Show my orders excluding cancelled",
    )
    assert neg_order_dropped.status == "invalid_parameters"
    assert neg_order_dropped.execution is None

    neg_ticket_positive = _run(
        {
            "intent": "ticket",
            "operation": "list_tickets",
            "entity": {"type": "ticket", "selector": "none"},
            "parameters": {"status": "closed"},
        },
        question="Show my tickets that aren't closed",
    )
    assert neg_ticket_positive.status == "invalid_parameters"
    assert neg_ticket_positive.execution is None

    ambiguous_price = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes"},
        },
        question="Shoes around ₹500",
    )
    assert ambiguous_price.status == "invalid_parameters"
    assert ambiguous_price.execution is None

    negated_price = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "shoes"},
        },
        question="Shoes not under ₹500",
    )
    assert negated_price.status == "invalid_parameters"
    assert negated_price.execution is None


def test_conflicting_request_allows_valid_natural_language_paraphrases(monkeypatch):
    _patch_repos(monkeypatch)

    order_paraphrase = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "latest"},
            "requested_fields": ["status"],
        },
        question="Could you check my latest order and tell me its status?",
    )
    assert order_paraphrase.status == "resolved"
    assert order_paraphrase.execution.resolved_entity_id == ORDER_ID

    product_paraphrase = _run(
        {
            "intent": "product",
            "operation": "search_products",
            "entity": {"type": "product", "selector": "none"},
            "parameters": {"query": "running shoes", "max_price": {"amount": "500.00", "comparison": "lt"}},
        },
        question="Find running shoes under ₹500 and show me their prices",
    )
    assert product_paraphrase.status == "resolved"

    ticket_paraphrase = _run(
        {
            "intent": "ticket",
            "operation": "get_ticket",
            "entity": {"type": "ticket", "selector": "id", "id": str(TICKET_ID)},
            "parameters": {"include_messages": True},
        },
        question=f"Look up ticket {TICKET_ID} and show me the messages",
    )
    assert ticket_paraphrase.status == "resolved"

    # Truly mixed/conflicting requests are still caught
    truly_mixed = _run(
        {
            "intent": "order",
            "operation": "get_order",
            "entity": {"type": "order", "selector": "latest"},
        },
        question="Check my latest order and cancel it",
    )
    assert truly_mixed.status == "clarify"
    assert truly_mixed.clarification_reason == "multiple_requests"
