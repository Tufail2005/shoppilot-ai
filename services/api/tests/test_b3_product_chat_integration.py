"""End-to-end integration tests for BUG-01 / BUG-07 product & RAG relevance on the disposable stack."""

import json
import os
import uuid
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import rag as rag_service
from app.services.chat_selection import PRODUCT_CLARIFICATION
from tests.conftest import (
    ADMIN_DATABASE_URL,
    assert_empty_rag_corpus,
)
from tests.security_support import create_user, delete_user
from tests.test_phase_7_chat_integration import _parse_sse

pytestmark = pytest.mark.isolated_rag_corpus

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
_VECTOR = [1.0] + [0.0] * 767

_PRODUCT_PROMPTS = (
    "how many stock available.",
    "how many stock are leftover",
    "how many stock leftover.",
    "how many available stock",
    "How many units are left in stock?",
    "What is its price?",
    "Is this product available?",
)


class _StubEmbedding:
    def embed_documents(self, texts, **kwargs):
        return [list(_VECTOR) for _ in texts]

    def embed_query(self, texts, **kwargs):
        return [list(_VECTOR) for _ in texts]


class _AdversarialKnowledgeClassifierProvider:
    """Offline provider that misclassifies product questions as 'knowledge' and cites return policy if reached."""

    def __init__(self, *, classifier_intent: str | None = "knowledge"):
        self.classifier_intent = classifier_intent
        self.classifications: list[tuple[str, dict]] = []
        self.generations: list[str] = []
        self.syntheses: list[dict] = []

    def plan_request(self, _instruction, payload, _format, _tokens, **kwargs):
        data = json.loads(payload)
        question, history = data["question"], data["context"]
        self.classifications.append((question, history))
        if "return policy" in question.casefold():
            return '{"intent":"knowledge","operation":"rag_query","entity":{"type":"none","selector":"none"},"parameters":{}}'
        if question == "Show me my orders.":
            return '{"intent":"order","operation":"list_orders","entity":{"type":"order","selector":"none"},"parameters":{}}'
        if question.startswith("What is the price of "):
            return json.dumps({
                "intent": "product",
                "operation": "search_products",
                "entity": {"type": "product", "selector": "none"},
                "parameters": {"query": question.removeprefix("What is the price of ").rstrip("?")},
            })
        if self.classifier_intent is None:
            return '{"intent":"clarify","operation":"clarify","entity":{"type":"none","selector":"none"},"parameters":{},"ambiguity_reason":"unclear_intent"}'
        if self.classifier_intent == "knowledge":
            return '{"intent":"knowledge","operation":"rag_query","entity":{"type":"none","selector":"none"},"parameters":{}}'
        return json.dumps({"intent": self.classifier_intent, "operation": "unsupported", "entity": {"type": "none", "selector": "none"}, "parameters": {}, "unsupported_reason": "out_of_scope"})

    def synthesize_response(self, _instruction, payload, *_args, **_kwargs):
        data = json.loads(payload)
        self.syntheses.append(data)
        return json.dumps({"answer": data["verified_replies"][0]})

    def generate(self, prompt, **kwargs):
        self.generations.append(prompt.question)
        return json.dumps({
            "outcome": "answer",
            "claims": [{
                "text": "The return window is 30 days.",
                "support": [{"source_number": 1, "quote": "The return window is 30 days."}],
            }],
        })


@pytest.fixture
def disposable_chat_env():
    assert_empty_rag_corpus()
    created_conversations: list[uuid.UUID] = []
    created_documents: list[uuid.UUID] = []
    created_products: list[uuid.UUID] = []

    user = create_user(role="customer")
    provider = _AdversarialKnowledgeClassifierProvider()
    app.dependency_overrides[rag_service.get_query_embedding_provider] = lambda: _StubEmbedding()
    app.dependency_overrides[rag_service.get_generation_provider] = lambda: provider
    headers = {"Authorization": f"Bearer {user.access_token}"}

    try:
        yield provider, headers, created_conversations, created_documents, created_products
    finally:
        app.dependency_overrides.pop(rag_service.get_query_embedding_provider, None)
        app.dependency_overrides.pop(rag_service.get_generation_provider, None)
        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            if created_conversations:
                conn.execute("DELETE FROM public.conversations WHERE id = ANY(%s::uuid[])", (created_conversations,))
            if created_documents:
                conn.execute("DELETE FROM public.documents WHERE id = ANY(%s::uuid[])", (created_documents,))
            if created_products:
                conn.execute("DELETE FROM public.products WHERE id = ANY(%s::uuid[])", (created_products,))
            conn.commit()
        delete_user(user)


def _seed_product(created_products: list[uuid.UUID], *, stock: int = 17, price: Decimal = Decimal("49.50")) -> dict:
    product_id = uuid.uuid4()
    sku = f"SKU-BUG01-{product_id.hex[:8].upper()}"
    name = f"Widget {product_id.hex[:6]}"
    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO public.products (id, sku, name, description, price, stock, category) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (product_id, sku, name, "Test product", price, stock, "Hardware"),
        )
        conn.commit()
    created_products.append(product_id)
    return {"id": product_id, "sku": sku, "name": name, "price": price, "stock": stock}


def _seed_return_policy(created_documents: list[uuid.UUID]) -> None:
    doc_id = uuid.uuid4()
    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
        conn.execute(
            "INSERT INTO public.documents (id, title, storage_path, visibility, status) "
            "VALUES (%s, %s, %s, 'public', 'ready')",
            (doc_id, "ShopPilot_Return_Policy_Test", f"test/{doc_id}.pdf"),
        )
        conn.execute(
            "INSERT INTO public.document_chunks (document_id, chunk_index, content, embedding) "
            "VALUES (%s, 0, %s, %s::extensions.vector)",
            (doc_id, "The return window is 30 days.", str(_VECTOR)),
        )
        conn.commit()
    created_documents.append(doc_id)


def _send(
    client: TestClient,
    headers: dict[str, str],
    conversation_id: uuid.UUID,
    message: str,
    product_id: uuid.UUID | None,
) -> dict:
    payload = {"client_message_id": str(uuid.uuid4()), "message": message}
    if product_id is not None:
        payload["product_id"] = str(product_id)
    resp = client.post(f"/conversations/{conversation_id}/messages", headers=headers, json=payload)
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    assistant_events = [data for name, data in events if name == "assistant_message"]
    assert len(assistant_events) == 1, events
    assert events[-1][0] == "done"
    assert events[-1][1]["assistant_message_id"] == assistant_events[0]["id"]
    persisted = client.get(f"/conversations/{conversation_id}/messages", headers=headers).json()["items"]
    assert any(row["id"] == assistant_events[0]["id"] and row["content"] == assistant_events[0]["content"]
               for row in persisted)
    return assistant_events[0]


def _tool_runs_for_conversation(conversation_id: uuid.UUID) -> list[tuple[str, str]]:
    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
        rows = conn.execute(
            "SELECT tool_name, result->>'outcome' FROM public.tool_runs WHERE conversation_id = %s ORDER BY created_at",
            (conversation_id,),
        ).fetchall()
    return [(r[0], r[1]) for r in rows]


@pytest.mark.parametrize("with_policy_doc", [False, True])
@pytest.mark.parametrize("with_prior_return_turn", [False, True])
@pytest.mark.parametrize("prompt", _PRODUCT_PROMPTS)
def test_e2e_product_questions_with_selected_product_execute_search_products(
    disposable_chat_env, client: TestClient, with_policy_doc, with_prior_return_turn, prompt
):
    provider, headers, created_conversations, created_documents, created_products = disposable_chat_env
    product = _seed_product(created_products, stock=23, price=Decimal("84.25"))
    if with_policy_doc:
        _seed_return_policy(created_documents)

    conv_id = uuid.uuid4()
    created_conversations.append(conv_id)

    if with_prior_return_turn:
        prior = _send(client, headers, conv_id, "What is the return policy?", None)
        if with_policy_doc:
            assert "The return window is 30 days." in prior["content"]
            assert len(prior["citations"]) == 1

    reply = _send(client, headers, conv_id, prompt, product["id"])

    assert product["name"] in reply["content"]
    if "price" in prompt:
        assert f"₹{product['price']:.2f}" in reply["content"]
    else:
        assert f"{product['stock']}" in reply["content"]
    assert str(product["id"]) not in reply["content"]
    assert provider.syntheses[-1]["data"]["records"] == [{
        "name": product["name"], "sku": product["sku"], "category": "Hardware",
        "price": f"₹{product['price']:.2f}", "stock": product["stock"], "in_stock": True,
    }]
    assert reply["content"] == provider.syntheses[-1]["verified_replies"][0]
    assert reply["citations"] == []
    assert "30 days" not in reply["content"]
    assert ("search_products", "ok") in _tool_runs_for_conversation(conv_id)
    assert prompt not in provider.generations


@pytest.mark.parametrize("with_policy_doc", [False, True])
@pytest.mark.parametrize("with_prior_return_turn", [False, True])
@pytest.mark.parametrize("prompt", _PRODUCT_PROMPTS)
def test_e2e_product_questions_without_selected_product_clarify_without_rag_citations(
    disposable_chat_env, client: TestClient, with_policy_doc, with_prior_return_turn, prompt
):
    provider, headers, created_conversations, created_documents, _ = disposable_chat_env
    if with_policy_doc:
        _seed_return_policy(created_documents)

    conv_id = uuid.uuid4()
    created_conversations.append(conv_id)

    if with_prior_return_turn:
        _send(client, headers, conv_id, "What is the return policy?", None)

    reply = _send(client, headers, conv_id, prompt, None)

    assert reply["content"] == PRODUCT_CLARIFICATION
    assert reply["citations"] == []
    assert "30 days" not in reply["content"]
    assert _tool_runs_for_conversation(conv_id) == []
    assert prompt not in provider.generations


def test_catalog_targets_and_order_context_through_sse(disposable_chat_env, client: TestClient):
    provider, headers, conversations, _, products = disposable_chat_env
    selected = _seed_product(products, stock=23, price=Decimal("84.25"))
    explicit = _seed_product(products, stock=11, price=Decimal("29.95"))
    conv_id = uuid.uuid4()
    conversations.append(conv_id)

    order = _send(client, headers, conv_id, "Show me my orders.", selected["id"])
    assert order["content"] == "You don't have any matching orders."
    reply = _send(client, headers, conv_id, "What is its price?", selected["id"])
    assert reply["content"] == f"The price of {selected['name']} is ₹84.25."
    for product_id in (selected["id"], None):
        reply = _send(client, headers, conv_id, f"How many stock available of SKU: {explicit['sku']}", product_id)
        assert reply["content"] == f"{explicit['name']} has 11 units left in stock."
    reply = _send(client, headers, conv_id, f"What is the price of {explicit['name']}?", selected["id"])
    assert reply["content"] == f"The price of {explicit['name']} is ₹29.95."
    reply = _send(client, headers, conv_id, "What is its price?", uuid.uuid4())
    assert reply["content"] == PRODUCT_CLARIFICATION
    reply = _send(client, headers, conv_id, "What is its price?", explicit["id"])
    assert reply["content"] == f"The price of {explicit['name']} is ₹29.95."
    original = provider.plan_request
    provider.plan_request = lambda instruction, payload, *args, **kwargs: original(
        instruction,
        json.dumps({"question": f"What is the price of {selected['name']}?", "context": json.loads(payload)["context"]}),
        *args,
        **kwargs,
    )
    from app.services import chat_tools
    reply = _send(client, headers, conv_id, "Is the unknown model in stock?", explicit["id"])
    assert reply["content"] == chat_tools._FAILURE_TEXT["invalid_input"]

    assert _tool_runs_for_conversation(conv_id) == [
        ("list_orders", "empty"), *[("search_products", "ok")] * 5,
    ]
    assert len(provider.syntheses) == 5
