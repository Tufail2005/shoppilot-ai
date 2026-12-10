from dataclasses import replace

import pytest

from app.services import chat_selection
from app.services.conversation_memory import normalized_policy_followup
from app.services.plan_resolver import PlanResolutionContext
from tests.test_plan_resolver import ORDER_ID, ORDER_ID_2, PRODUCT_ID, PRODUCT_ID_2, TICKET_ID, _patch_repos, _run


@pytest.mark.parametrize(("question", "expected"), [
    ("What about after five days?", "what about after 5 days?"),
    ("What if it has been ten calendar days?", "what if it has been 10 calendar days?"),
    ("What about after 7 days?", "What about after 7 days?"),
    ("I ordered ten days ago. Where is it?", None),
])
def test_policy_normalization_only_handles_elapsed_followups(question, expected):
    assert normalized_policy_followup(question) == expected


def test_resolver_prioritizes_ui_and_explicit_selection_but_preserves_ordinal_slots(monkeypatch):
    _patch_repos(monkeypatch)
    proposed = {"intent": "product", "operation": "search_products",
                "entity": {"type": "product", "selector": "active"}, "parameters": {}}
    context = PlanResolutionContext(
        question="", active_topic="product", active_product_id=PRODUCT_ID,
        selected_product_id=PRODUCT_ID_2, active_order_id=ORDER_ID,
        previous_reference=("product_list", (None, PRODUCT_ID)), prior_reference_loaded=True,
    )

    def resolve(question, **updates):
        return _run(proposed, question, res_ctx=replace(context, question=question, **updates))

    assert resolve("What's its price?").execution.resolved_entity_id == PRODUCT_ID_2
    name = resolve("What is the price of Running Shoes?")
    assert name.execution.resolved_entity_id is None and name.execution.arguments.query == "running shoes"
    assert resolve(f"Show product {PRODUCT_ID}").execution.resolved_entity_id == PRODUCT_ID
    assert resolve("Could you price the second item?").execution.resolved_entity_id == PRODUCT_ID
    assert resolve("Could you price the first item?").status == "resource_unavailable"
    assert resolve("Show my order status").status == "clarify"
    assert resolve("Show order id: not-a-uuid").status == "invalid_parameters"
    assert resolve("How much for it?", selected_product_id=None, selected_product_unavailable=True).status == (
        "resource_unavailable"
    )
    count = resolve("How many products are in the catalogue?")
    assert count.execution.resolved_entity_id is None
    assert not chat_selection.catalogue_count("how many are available")


def test_resolver_rejects_context_id_that_disagrees_with_the_topic_or_requested_position(monkeypatch):
    _patch_repos(monkeypatch)
    proposed = {"intent": "order", "operation": "get_order",
                "entity": {"type": "order", "selector": "id", "id": str(ORDER_ID_2)}}
    context = PlanResolutionContext(
        question="What happened to it?", active_topic="ticket", active_ticket_id=TICKET_ID,
        active_order_id=ORDER_ID_2, previous_reference=("order_list", (ORDER_ID, ORDER_ID_2)),
        prior_reference_loaded=True,
    )
    def resolve(question):
        return _run(proposed, question, res_ctx=replace(context, question=question))

    assert resolve(context.question).status == "clarify"
    assert resolve("What about the first one?").status == "clarify"
    assert resolve("What about my order status?").execution.resolved_entity_id == ORDER_ID_2
