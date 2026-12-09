import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services import chat_graph, chat_intent, chat_tools, generation
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE


ABSTAIN = '{"outcome":"abstain","claims":[]}'
RETURN = "Customers may request a return within 21 calendar days of delivery."
INVESTIGATION = "A parcel search can be opened within 21 calendar days of dispatch."


def proposal(text, quote, number=1):
    return json.dumps({"outcome": "answer", "claims": [
        {"text": text, "support": [{"source_number": number, "quote": quote}]},
    ]})


def generate(monkeypatch, question, raw, *contents, topic=None):
    chunks = [
        {"id": uuid4(), "document_id": uuid4(), "title": "Store return policy and warranty notices",
         "chunk_index": 0, "content": content}
        for content in contents
    ]
    retrieve = AsyncMock(return_value=chunks)
    monkeypatch.setattr(generation.retrieval_service, "retrieve", retrieve)
    prompts = []

    def respond(prompt):
        prompts.append(prompt)
        return raw

    result = asyncio.run(generation.generate_rag_answer(
        None, None, SimpleNamespace(generate=respond), query=question, user_role="customer",
        topic_hint=topic, require_topic=topic is not None, chat_scope=True,
    ))
    retrieve.assert_awaited_once()
    return result, prompts


@pytest.mark.parametrize(("quote", "content"), [
    (INVESTIGATION, INVESTIGATION),
    (INVESTIGATION, f"{RETURN} {INVESTIGATION}"),
    ("within 21 calendar days", f"{RETURN} {INVESTIGATION}"),
    ("within 21 business days", RETURN.replace("calendar", "business")),
    ("within 21 calendar days of dispatch", RETURN.replace("delivery", "dispatch")),
])
def test_equal_number_does_not_establish_return_deadline(monkeypatch, quote, content):
    raw = proposal("The return deadline is 21 calendar days after delivery.", quote)
    result, _ = generate(monkeypatch, "What is the return time limit?", raw, content, RETURN)
    assert result == generation.RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())


def test_correct_source_links_its_own_return_predicate(monkeypatch):
    raw = proposal("The return deadline is 21 calendar days after delivery.", "within 21 calendar days of delivery", 2)
    result, prompts = generate(monkeypatch, "What is the return time limit?", raw, INVESTIGATION, RETURN)
    assert result.answer == "The return deadline is 21 calendar days after delivery. [2]"
    assert result.citations[0].chunk_id == prompts[0].sources[1].chunk_id


@pytest.mark.parametrize(("elapsed", "decision"), [(0, "within"), (21, "within"), (22, "outside")])
def test_elapsed_return_followup_uses_customer_hypothetical_and_source_rule(monkeypatch, elapsed, decision):
    raw = proposal(f"At {elapsed} days the return deadline has passed.", RETURN)
    result, prompts = generate(monkeypatch, f"What if it's been {elapsed} days since delivery?", raw, RETURN,
                               topic="return policy")
    assert f"{elapsed} days since delivery, that's {decision} the 21-calendar-day return window" in result.answer
    assert result.citations[0].chunk_id == prompts[0].sources[0].chunk_id


def test_already_grounded_followup_keeps_original_verdict(monkeypatch):
    text = "The request is outside the 21-calendar-day return window."
    result, _ = generate(monkeypatch, "What if it has been 22 days?", proposal(text, RETURN), RETURN,
                         topic="return policy")
    assert result.answer == f"{text} [1]"


def test_grounded_threshold_alone_cannot_prove_wrong_elapsed_verdict(monkeypatch):
    text = "The return request is outside the 21-calendar-day return window."
    result, _ = generate(monkeypatch, "What if it has been 21 days?", proposal(text, RETURN), RETURN,
                         topic="return policy")
    assert "that's within" in result.answer


@pytest.mark.parametrize(("question", "topic", "raw", "contents"), [
    ("What if it's been 22 days?", None, ABSTAIN, (RETURN,)),
    ("What if it's been 22 days?", "return policy", ABSTAIN, (RETURN, RETURN.replace("21", "28"))),
    ("What if it's been 22 days?", "return policy", ABSTAIN, (RETURN.replace("calendar", "business"),)),
    ("What if it's been 22 days since purchase?", "return policy", ABSTAIN, (RETURN,)),
    ("What if it's been 22 days?", "return policy", proposal("Your refund was issued.", RETURN), (RETURN,)),
    ("What if it's been 22 days?", "return policy",
     proposal("At 22 days the return deadline has passed.", RETURN, 99), (RETURN,)),
])
def test_elapsed_return_does_not_rewrite_ambiguous_or_unsafe_requests(monkeypatch, question, topic, raw, contents):
    result, _ = generate(monkeypatch, question, raw, *contents, topic=topic)
    assert result == generation.RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())


class ReadOnlyPool:
    @asynccontextmanager
    async def connection(self, *, timeout):
        yield self

    @asynccontextmanager
    async def cursor(self):
        yield self


@pytest.mark.parametrize(("prompt", "kind", "foreign"), [
    ("Could you view order {id} without modifying it?", "order", False),
    ("Please show my order {id} without updating it.", "order", True),
    ("मेरा ऑर्डर {id} दिखाइए।", "order", False),
    ("कृपया मेरा order {id} दिखाओ।", "order", True),
    ("कृपया मेरी नवीनतम टिकट दिखाएँ।", "ticket", False),
    ("मेरी latest ticket दिखाइए।", "ticket", False),
])
def test_read_variants_use_real_registry_and_owned_adapter(monkeypatch, prompt, kind, foreign):
    customer, conversation, key = uuid4(), uuid4(), uuid4()
    timestamp = datetime.now(UTC)

    def require_capability(capability):
        assert capability == chat_tools.REGISTRY[chat_tools.Tool(f"get_{kind}")].capability

    auth = SimpleNamespace(customer_id=customer, require_capability=require_capability)
    authorize = AsyncMock(return_value=auth)
    monkeypatch.setattr(chat_tools, "build_customer_request_context", authorize)
    monkeypatch.setattr(chat_tools, "observe_run", AsyncMock())
    no_selection = AsyncMock(return_value=chat_intent.NoSelection(tool=None))
    monkeypatch.setattr(chat_intent, "select_operation", no_selection)
    rows = AsyncMock(return_value=[{"id": key}])
    order = AsyncMock(return_value={"id": key, "status": "shipped", "created_at": timestamp,
                                    "total": Decimal("8.00"), "currency": "USD", "items": []})
    if foreign:
        order.side_effect = HTTPException(404)
    ticket = AsyncMock(return_value={"id": key, "status": "open", "subject": "Lamp help",
                                     "created_at": timestamp, "updated_at": timestamp})
    monkeypatch.setattr(chat_tools.ticket_rows, "list_customer_page", rows)
    monkeypatch.setattr(chat_tools.orders, "get_order", order)
    monkeypatch.setattr(chat_tools.tickets, "get_ticket", ticket)
    messages = AsyncMock(side_effect=AssertionError("summary reads must not fetch ticket messages"))
    monkeypatch.setattr(chat_tools.ticket_messages, "visible_excerpts", messages)
    pool = ReadOnlyPool()
    pool.execute = AsyncMock()

    async def exercise():
        work = SimpleNamespace(question=prompt.format(id=key), deadline_at=asyncio.get_running_loop().time() + 20,
                               cutoff=None)
        execution = SimpleNamespace(route=kind, work=work, pool=pool, message_id=uuid4(), attempt_id=uuid4(),
                                    scope={"customer": customer, "conversation": conversation})
        return await chat_graph._business_or_template(execution, chat_graph.ReplyTemplate.CLARIFY)

    response = asyncio.run(exercise())
    assert response.tool == chat_tools.Tool(f"get_{kind}")
    assert response.result.outcome == ("not_found" if foreign else "ok")
    if foreign:
        assert response.evidence == chat_tools.Evidence()
        rendered, reference_kind, ids = chat_tools.render(response, kind)
        assert rendered == chat_tools.RESOURCE_UNAVAILABLE and reference_kind is None and not ids
    pool.execute.assert_any_await("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    authorize.assert_awaited_once_with(pool, user_id=customer, conversation_id=conversation)
    no_selection.assert_not_awaited()
    if kind == "ticket":
        rows.assert_awaited_once_with(pool, customer_id=customer, status=None, limit=1, offset=0)
        ticket.assert_awaited_once_with(pool, user_id=customer, ticket_id=key, customer_view=True, summary_only=True)
        messages.assert_not_awaited()
    else:
        order.assert_awaited_once_with(pool, user_id=customer, order_id=key, customer_view=True, item_limit=21)


@pytest.mark.parametrize("prompt", [
    "View order {id} and then change it.",
    "View order {id} without changing it, but update its address.",
    "Don't show order {id} without changing it.",
    "मेरा ऑर्डर {id} और {other} दिखाएँ।",
    "मेरा ऑर्डर {id} रद्द करो।",
    "मेरी latest closed ticket दिखाओ।",
    "मेरी latest ticket दिखाओ और उसे बंद करो।",
])
def test_only_a_complete_single_read_matches_new_grammar(prompt):
    text = chat_graph.chat_selection.normalized_request(prompt.format(id=uuid4(), other=uuid4()))
    assert chat_graph.chat_selection.detail_request(text, indirect=True) is None


@pytest.mark.parametrize(("case_name", "quote", "content"), [
    ("refund-processing-deadline",
     "Return refunds are processed within 21 calendar days of delivery.",
     "Return refunds are processed within 21 calendar days of delivery."),
    ("delivery-vs-dispatch",
     "Customers may request a return within 21 calendar days of dispatch.",
     "Customers may request a return within 21 calendar days of dispatch."),
    ("return-shipping-vs-eligibility",
     "Return shipping labels expire within 21 calendar days of delivery.",
     "Return shipping labels expire within 21 calendar days of delivery."),
    ("replacement-packaging-obligation",
     "Customers must return replacement packaging within 21 calendar days of delivery.",
     "Customers must return replacement packaging within 21 calendar days of delivery."),
    ("negated-return-condition",
     "Return of opened items is not accepted within 21 calendar days of delivery.",
     "Return of opened items is not accepted within 21 calendar days of delivery."),
    ("different-product-subject",
     "Customers may return clearance headphones within 21 calendar days of delivery.",
     "Customers may return clearance headphones within 21 calendar days of delivery."),
    ("multiple-deadlines-ambiguous-quote",
     "within 21 calendar days of delivery",
     "Customers may request a return within 21 calendar days of delivery. "
     "Return shipping labels expire within 21 calendar days of delivery."),
    ("conflicting-authoritative-evidence",
     "Customers may request a return within 21 calendar days of delivery.",
     "Customers may request a return within 21 calendar days of delivery. "
     "Customers may request a return within 30 calendar days of delivery."),
    ("wrong-predicate-matching-number",
     "Return authorization is voided within 21 calendar days of delivery.",
     "Return authorization is voided within 21 calendar days of delivery."),
])
@pytest.mark.parametrize("chat_scope", [False, True])
def test_held_out_adversarial_return_predicates_abstain(monkeypatch, case_name, quote, content, chat_scope):
    raw = proposal("The return deadline is 21 calendar days after delivery.", quote)
    chunks = [
        {"id": uuid4(), "document_id": uuid4(), "title": f"Policy ({case_name})",
         "chunk_index": 0, "content": content}
    ]
    retrieve = AsyncMock(return_value=chunks)
    monkeypatch.setattr(generation.retrieval_service, "retrieve", retrieve)
    result = asyncio.run(generation.generate_rag_answer(
        None, None, SimpleNamespace(generate=lambda _prompt: raw),
        query="What is the return time limit?", user_role="customer", chat_scope=chat_scope,
    ))
    assert result == generation.RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())


@pytest.mark.parametrize("valid_sentence", [
    "Customers may return eligible items within 21 calendar days of delivery.",
    "Purchased products can be returned within 21 calendar days of delivery.",
    "Returns are permitted for 21 calendar days of delivery.",
    "A return may be requested within 21 calendar days of delivery.",
])
@pytest.mark.parametrize("chat_scope", [False, True])
def test_valid_alternative_return_wording_publishes(monkeypatch, valid_sentence, chat_scope):
    raw = proposal("Customers can return eligible items within 21 calendar days of delivery.", valid_sentence)
    chunks = [
        {"id": uuid4(), "document_id": uuid4(), "title": "Return policy",
         "chunk_index": 0, "content": valid_sentence}
    ]
    retrieve = AsyncMock(return_value=chunks)
    monkeypatch.setattr(generation.retrieval_service, "retrieve", retrieve)
    result = asyncio.run(generation.generate_rag_answer(
        None, None, SimpleNamespace(generate=lambda _prompt: raw),
        query="What is the return time limit?", user_role="customer", chat_scope=chat_scope,
    ))
    assert result.answer == "Customers can return eligible items within 21 calendar days of delivery. [1]"
    assert len(result.citations) == 1


def test_chat_message_rejects_blank_and_newline_only_but_allows_quoted_empty():
    from uuid import uuid4
    from pydantic import ValidationError
    from app.schemas.chat import ChatMessageIn

    for blank in ("", "   ", "\n\t\n", " \r\n "):
        with pytest.raises(ValidationError):
            ChatMessageIn(client_message_id=uuid4(), message=blank)

    valid = ChatMessageIn(client_message_id=uuid4(), message='""')
    assert valid.message == '""'


def test_selected_product_context_resolves_stock_question_without_repeating_name(monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4
    from app.schemas import chat_tools as tool_schema
    from app.services import chat_graph, chat_intent
    from app.services.conversation_memory import MemoryWork

    product_id = uuid4()
    work = MemoryWork(
        cutoff=(datetime.now(timezone.utc), uuid4()),
        question="how many stock leftover.",
        deadline_at=9999999999.0,
        limiters=None,
        provider=None,
        product_id=product_id,
    )
    execution = chat_graph.Execution(
        pool=None,
        embedding_provider=None,
        scope={},
        message_id=uuid4(),
        work=work,
        selected_product_id=product_id,
    )

    monkeypatch.setattr(
        chat_intent,
        "classify",
        AsyncMock(return_value=chat_intent.SupportDecision(intent=None)),
    )
    runtime = SimpleNamespace(context=execution)
    asyncio.run(chat_graph.classify_intent({}, runtime))

    assert execution.route == "product"
    assert isinstance(execution.decision, chat_intent.CatalogOperation)
    assert execution.decision.tool == "search_products"
    assert execution.decision.arguments == tool_schema.ProductSearch(limit=1)

    # Return policy questions with product context still route to knowledge.
    work.question = "What is the return policy?"
    monkeypatch.setattr(
        chat_intent,
        "classify",
        AsyncMock(return_value=chat_intent.SupportDecision(intent="knowledge")),
    )
    asyncio.run(chat_graph.classify_intent({}, runtime))
    assert execution.route == "knowledge"


def test_relevant_policy_question_returns_grounded_answer_with_citation(monkeypatch):
    policy = "The return window is 30 days."
    raw = proposal("The return window is 30 days.", policy)
    result, prompts = generate(monkeypatch, "What is the return policy?", raw, policy)
    assert result.answer == "The return window is 30 days. [1]"
    assert len(result.citations) == 1
    assert result.citations[0].chunk_id == prompts[0].sources[0].chunk_id


@pytest.mark.parametrize("question", [
    "How do I cancel an order?",
    "Can I cancel my order before it ships?",
    "How do I exchange an item?",
    "What are your store hours?",
])
def test_unrelated_policy_question_abstains_instead_of_returning_return_window(monkeypatch, question):
    policy = "The return window is 30 days."
    raw = proposal("The return window is 30 days.", policy)
    result, _ = generate(monkeypatch, question, raw, policy)
    assert result == generation.RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())


def test_cancellation_question_with_cancellation_evidence_succeeds(monkeypatch):
    cancellation_doc = "Orders can be cancelled before dispatch from the Orders page."
    raw = proposal("Orders can be cancelled before dispatch.", "Orders can be cancelled before dispatch")
    result, prompts = generate(monkeypatch, "How do I cancel an order?", raw, cancellation_doc)
    assert result.answer == "Orders can be cancelled before dispatch. [1]"
    assert len(result.citations) == 1
    assert result.citations[0].chunk_id == prompts[0].sources[0].chunk_id


@pytest.mark.parametrize(("elapsed", "raw"), [
    (45, proposal("The return window is 30 days.", "The return window is 30 days.")),
    (45, ABSTAIN),
    (45, proposal("No, 45 days is outside the 30-day return window.", "The return window is 30 days.")),
    (45, proposal("Yes, 45 days is within the 30-day return window.", "The return window is 30 days.")),
])
def test_standalone_elapsed_return_outside_window_reasons_with_citation(monkeypatch, elapsed, raw):
    policy = "The return window is 30 days."
    result, prompts = generate(monkeypatch, f"Can I return a product after {elapsed} days?", raw, policy)
    assert result.answer == f"No, {elapsed} days is outside the 30-day return window. [1]"
    assert len(result.citations) == 1
    assert result.citations[0].chunk_id == prompts[0].sources[0].chunk_id


def test_standalone_elapsed_return_within_window_reasons_with_citation(monkeypatch):
    policy = "The return window is 30 days."
    raw = proposal("The return window is 30 days.", policy)
    result, prompts = generate(monkeypatch, "Can I return a product after 20 days?", raw, policy)
    assert result.answer == "Yes, 20 days is within the 30-day return window. [1]"
    assert len(result.citations) == 1
    assert result.citations[0].chunk_id == prompts[0].sources[0].chunk_id


@pytest.mark.parametrize(("question", "policy"), [
    ("Can I return a product after 45 days?", "Returns are accepted within 30 business days."),
    ("Can I return a product after 45 days since purchase?", "Customers may request a return within 30 calendar days of delivery."),
])
def test_standalone_elapsed_return_abstains_on_incompatible_unit_or_start(monkeypatch, question, policy):
    result, _ = generate(monkeypatch, question, ABSTAIN, policy)
    assert result == generation.RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())


@pytest.mark.parametrize("question", [
    "how many stock are leftover",
    "how many stock leftover.",
    "how many available stock",
    "How many units are left in stock?",
    "What is its price?",
    "Is this product available?",
])
@pytest.mark.parametrize("classifier_intent", ["knowledge", None, "product"])
def test_product_attribute_questions_route_to_catalog_with_selected_product_and_clarify_without(
    monkeypatch, question, classifier_intent
):
    from datetime import datetime, timezone
    from uuid import uuid4
    from app.schemas import chat_tools as tool_schema
    from app.services import chat_graph, chat_intent
    from app.services.conversation_memory import MemoryWork

    product_id = uuid4()

    if classifier_intent == "product":
        decision = chat_intent.ProductDecision(intent="product", product_scope="general_information")
    else:
        decision = chat_intent.SupportDecision(intent=classifier_intent)

    monkeypatch.setattr(chat_intent, "classify", AsyncMock(return_value=decision))

    # 1. With selected product: must route to product SEARCH_PRODUCTS for the verified record even if the classifier would report knowledge.
    work = MemoryWork(
        cutoff=(datetime.now(timezone.utc), uuid4()),
        question=question,
        deadline_at=9999999999.0,
        limiters=None,
        provider=None,
        product_id=product_id,
    )
    execution_with = chat_graph.Execution(
        pool=None,
        embedding_provider=None,
        scope={},
        message_id=uuid4(),
        work=work,
        selected_product_id=product_id,
    )
    asyncio.run(chat_graph.classify_intent({}, SimpleNamespace(context=execution_with)))
    assert execution_with.route == "product"
    assert isinstance(execution_with.decision, chat_intent.CatalogOperation)
    assert execution_with.decision.tool == "search_products"
    assert execution_with.decision.arguments == tool_schema.ProductSearch(limit=1)

    # 2. Without selected product: must route to clarify (never knowledge/RAG).
    if classifier_intent != "product":
        work_without = MemoryWork(
            cutoff=(datetime.now(timezone.utc), uuid4()),
            question=question,
            deadline_at=9999999999.0,
            limiters=None,
            provider=None,
            product_id=None,
        )
        execution_without = chat_graph.Execution(
            pool=None,
            embedding_provider=None,
            scope={},
            message_id=uuid4(),
            work=work_without,
        )
        asyncio.run(chat_graph.classify_intent({}, SimpleNamespace(context=execution_without)))
        assert execution_without.route == "clarify"


def test_inventory_question_reaching_rag_abstains_instead_of_returning_return_policy(monkeypatch):
    policy = "The return window is 30 days."
    raw = proposal("The return window is 30 days.", policy)
    result, _ = generate(monkeypatch, "how many stock are leftover", raw, policy)
    assert result == generation.RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())


def test_general_lexical_relevance_guard_abstains_on_unrelated_topics(monkeypatch):
    policy = "The return window is 30 days."
    raw = proposal("The return window is 30 days.", policy)
    result, _ = generate(monkeypatch, "Do you offer gift wrapping?", raw, policy)
    assert result == generation.RagAnswer(INSUFFICIENT_EVIDENCE_MESSAGE, ())
