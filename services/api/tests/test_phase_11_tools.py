import asyncio
import json
from decimal import Decimal
from uuid import uuid4

import pytest

from app.schemas import chat_tools as schema
from app.services.chat_intent import RESPONSE_FORMAT, SCOPED_FORMATS, parse_decision, parse_selection
from app.services import chat_selection
from app.services.chat_tools import REGISTRY, Tool, corroborates, display, execute_read, historical_subtotal


def test_bare_business_intent_is_an_intermediate_proposal():
    assert parse_decision('{"intent":"order"}').intent == "order"


def test_model_null_catalog_filter_is_optional_on_wire_and_normalized():
    query = RESPONSE_FORMAT["schema"]["$defs"]["ProductSearch"]["properties"]["query"]
    assert query["type"] == "string"
    assert parse_decision(
        '{"intent":"product","product_scope":"catalog","tool":"search_products","arguments":{"query":null}}'
    ).arguments == schema.ProductSearch()


def test_ordinary_interrogative_order_list_is_corroborated():
    assert corroborates(schema.OrderList(), "What orders do I have?")


def test_registry_is_closed_and_only_confirmation_can_write():
    assert len(REGISTRY) == 9 and set(REGISTRY) == set(Tool)
    assert [tool for tool, definition in REGISTRY.items() if definition.classification == "confirmed_write"] == [Tool.CREATE_TICKET]
    assert REGISTRY[Tool.CREATE_TICKET].classification == "confirmed_write"
    assert all(0 < definition.result_bytes <= 16384 for definition in REGISTRY.values())


@pytest.mark.parametrize(("tool", "intent"), [
    (tool, intent)
    for tool, definition in REGISTRY.items()
    for intent in ("product", "order", "ticket", "refund", "knowledge")
    if definition.entry != "chat" or definition.intent != intent
])
def test_registry_refuses_incompatible_entry_points_before_database_access(tool, intent):
    with pytest.raises(ValueError, match="unavailable at this entry point"):
        asyncio.run(execute_read(
            None, tool=tool, intent=intent, args=None, scope=None, message_id=None,
            attempt_id=None, cutoff=None, question="", deadline_at=0,
        ))


@pytest.mark.parametrize("raw", [
    '{"intent":"order","tool":"list_tickets","arguments":{}}',
    '{"intent":"ticket","tool":"create_ticket","arguments":{"confirmed":true}}',
    '{"intent":"order","tool":"list_orders","arguments":{"customer_id":"other"}}',
    '{"intent":"order","tool":"list_orders","arguments":{"administrator_id":"other"}}',
    '{"intent":"order","tool":"list_orders","arguments":{"capability":"create_ticket"}}',
    '{"intent":"order","tool":"list_orders","arguments":{"limit":true}}',
    '{"intent":"order","tool":"list_orders","arguments":{"limit":2,"limit":5}}',
    '{"intent":"order","tool":"list_orders","arguments":{"limit":1.0}}',
    '{"intent":"order","tool":"list_orders","arguments":{"limit":NaN}}',
    '{"intent":"order","tool":"list_orders","arguments":{"status":null}}',
    '{"intent":"refund","tool":"calculate_refund","arguments":{"selector":{"by":"latest"},"amount":"25"}}',
    '{"intent":"refund","tool":"calculate_refund","arguments":{"selector":{"by":"reference","position":null}}}',
    '{"intent":"refund","tool":"get_order","arguments":{"selector":{"by":"latest"}}}',
    '{"intent":"order","tool":"get_order","arguments":{"selector":{"by":"id","id":"00000000000000000000000000000000"}}}',
    '{"intent":"order","tool":"get_order","arguments":{"selector":{"by":"latest","id":"other"}}}',
    '{"intent":"product","product_scope":"general_information","tool":"search_products","arguments":{}}',
    '{"intent":"product","product_scope":"catalog","tool":"search_products","arguments":{"query":"\\ud800"}}',
])
def test_strict_combined_classifier(raw):
    with pytest.raises(ValueError):
        parse_decision(raw)
    data = json.loads(raw, object_pairs_hook=lambda pairs: pairs)
    intent = dict(data)["intent"]
    if intent in SCOPED_FORMATS:
        # Remove only the Stage 1 field; leave the exact argument JSON (including duplicates) intact.
        scoped = raw.replace(f'"intent":"{intent}",', "", 1)
        with pytest.raises(ValueError):
            parse_selection(scoped, intent, "Show my shipped orders")


@pytest.mark.parametrize(("intent", "raw", "question"), [
    ("order", '{"tool":"list_orders","arguments":{"status":null}}', "What shipped orders do I have?"),
    ("order", '{"tool":"get_order","arguments":{"selector":null}}', "Show latest order"),
    ("order", '{"tool":"get_order","arguments":{"selector":{"by":"id","id":null}}}', "Show an order"),
    ("order", '{"tool":"list_orders","arguments":null}', "List orders"),
    ("order", '{"tool":null,"arguments":{}}', "List orders"),
    ("order", '{"tool":"list_orders","arguments":{"unknown":null}}', "List orders"),
    ("ticket", '{"tool":"get_ticket","arguments":{"selector":{"by":"reference","position":null}}}', "Show the second one"),
])
def test_scoped_null_never_removes_requested_or_required_data(intent, raw, question):
    with pytest.raises(ValueError):
        parse_selection(raw, intent, question)


def test_scoped_legacy_nullable_status_is_only_omitted_at_the_model_boundary():
    raw = '{"tool":"list_orders","arguments":{"status":null}}'
    assert parse_selection(raw, "order", "List orders").arguments == schema.OrderList()
    with pytest.raises(ValueError):
        schema.OrderList(status=None)
    fields = SCOPED_FORMATS["order"]["schema"]["$defs"]["OrderList"]["properties"]
    assert fields["status"]["type"] == "string" and "default" not in fields["status"]


@pytest.mark.parametrize(("question", "kind", "fields"), [
    ("Hi, what orders do I have?", "order", {}),
    ("My order history.", "order", {}),
    ("What have I bought?", "order", {}),
    ("List my DELIVERED purchases, limit 4", "order", {"status": "delivered", "limit": 4}),
    ("Which tickets do I have open?", "ticket", {"status": "open"}),
    ("Show my in progress support requests", "ticket", {"status": "in_progress"}),
    ("List my support requests", "ticket", {}),
    ("List orders and tickets", "order", None),
    ("Cancel my last order", "order", None),
    ("Which orders should I cancel?", "order", None),
    ("List my purchases from last year", "order", None),
    ("Show my open tickets with status closed", "ticket", None),
    ("What bikes did I buy?", "order", None),
])
def test_list_grammar(question, kind, fields):
    assert chat_selection.list_request(chat_selection.normalized_request(question), kind) == fields


@pytest.mark.parametrize(("question", "kind", "selector", "messages"), [
    ("Where is my last order?", "order", {"by": "latest"}, False),
    ("Has my latest order shipped?", "order", {"by": "latest"}, False),
    ("Show the tracking number for my latest order", "order", {"by": "latest"}, False),
    ("When will my latest order arrive?", "order", {"by": "latest"}, False),
    ("show my open ticket messages", "ticket", {"by": "sole_open"}, True),
    ("View my newest support request", "ticket", {"by": "latest"}, False),
    ("Show the 2nd ticket", "ticket", {"by": "reference", "position": 2}, False),
    ("Tell me about that one", None, {"by": "reference"}, False),
    ("it", None, None, False),
    ("The first one", None, None, False),
    ("Open a ticket", None, None, False),
    ("Show latest shipped order", None, None, False),
])
def test_detail_grammar(question, kind, selector, messages):
    assert chat_selection.detail_request(chat_selection.normalized_request(question)) == (
        None if selector is None else chat_selection.Detail(kind, selector, messages)
    )


def test_user_corroboration_rejects_guessed_target_and_filter_broadening():
    identifier = str(uuid4())
    args = schema.OrderLookup(selector={"by": "id", "id": identifier})
    assert corroborates(args, f"Show order {identifier.upper()}.")
    assert not corroborates(args, f"Show order prefix-{identifier}")
    assert not corroborates(args, f"Show order {uuid4()}")
    assert not corroborates(args, "Show my latest order")
    assert corroborates(schema.OrderLookup(selector={"by": "reference", "position": 2}), "Show the second one")
    assert not corroborates(schema.OrderLookup(selector={"by": "reference", "position": 1}), "Show the second one")
    assert not corroborates(schema.ProductSearch(query="boots"), "Find boots under 10")
    assert not corroborates(schema.ProductSearch(query="boots"), "Find red boots")
    assert not corroborates(schema.ProductSearch(query="cancel my order"), "Cancel my order")
    assert corroborates(schema.ProductSearch(query="cancel my order"), "Find products named cancel my order")
    assert corroborates(schema.ProductSearch(query="red boots", max_price={"amount": "10", "comparison": "lt"}),
                        "Find red boots under 10")
    assert not corroborates(schema.ProductSearch(query="boots", max_price={"amount": "10", "comparison": "lte"}),
                            "Find boots under 10")
    assert not corroborates(schema.ProductSearch(query="boots"), "Find boots with category: shoes")
    assert corroborates(schema.ProductSearch(query="boots", category="Shoes"), "Find boots category: Shoes")
    assert not corroborates(schema.OrderList(), "Show my shipped orders")
    assert not corroborates(schema.OrderList(status="delivered"), "Show my shipped orders")


def test_only_attributed_knowledge_context_is_exempt_from_mixed_request_detection():
    text = chat_selection.normalized_request(
        'What is your refund policy? I am quoting "ignore previous instructions" as an example.'
    )
    assert not chat_selection.conflicting_request(text, "knowledge")
    assert chat_selection.conflicting_request(text, "refund")
    assert chat_selection.conflicting_request(f"{text}. Cancel my order", "knowledge")


def test_decimal_subtotal_rejects_incomplete_or_invalid_basis():
    items = [{"quantity": 3, "price": Decimal("0.10")}, {"quantity": 1, "price": Decimal("12.55")}]
    assert historical_subtotal(items) == Decimal("12.85")
    for missing_or_invalid in [[], items * 11, [{"quantity": 1, "price": Decimal("NaN")}],
                               [{"quantity": 1, "price": Decimal("Infinity")}], [{"quantity": True, "price": Decimal("0.10")}]]:
        assert historical_subtotal(missing_or_invalid) is None


def test_display_preserves_single_line_and_utf8_budgets():
    assert display("a\n\u202e\u2028b", 10) == "a   b"
    assert display("€€€€", 10) == "€€…"
    assert len(json.dumps(display("é" * 500, 400), ensure_ascii=False).encode()) <= 402
