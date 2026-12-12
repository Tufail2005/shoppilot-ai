"""Controlled planner output through HTTP, real tools, SSE and PostgreSQL checkpoints."""

import asyncio
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import httpx
import pytest

from app.main import app
from app.services import chat, chat_graph, chat_tools
from tests.run_phase8_browser import free_port, server, wait_for
from tests.security_support import user_headers
from tests.test_phase_11_postgres import commerce
from tests.test_phase_9_memory import customers, database, fake_providers, policy, send, success
from tests.test_t22_1_postgres import _load_checkpoint_values


pytestmark = pytest.mark.isolated_rag_corpus


def plan(kind, operation, selector="active", *, parameters=None, position=None, entity_id=None):
    entity = {"type": "order" if kind == "refund" else kind, "selector": selector}
    if kind == "knowledge":
        entity["type"] = "none"
    if position is not None:
        entity["position"] = position
    if entity_id is not None:
        entity["id"] = str(entity_id)
    return {"intent": kind, "operation": operation, "entity": entity, "parameters": parameters or {},
            "follow_up_to_previous": selector in {"active", "reference"}}


@pytest.fixture
def controlled(fake_providers, monkeypatch):
    proposals, payloads = {}, []

    def plan_request(_instruction, payload, *_args, **_kwargs):
        data = json.loads(payload)
        payloads.append(data)
        return json.dumps(proposals[data["question"]])

    monkeypatch.setattr(fake_providers, "plan_request", plan_request)
    return proposals, payloads


def state(conversation):
    with database() as conn:
        thread, = conn.execute(
            "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s", (conversation,),
        ).fetchone()
    return asyncio.run(_load_checkpoint_values(thread))


def test_chains_use_verified_current_facts_across_topics_and_graph_restart(
    client, customers, commerce, fake_providers, controlled, monkeypatch,
):
    owner, _ = customers
    nonce, product, other_product, latest, _, _, ticket = commerce
    conv = uuid4()
    proposals, payloads = controlled
    context_calls = []
    build = chat.build_customer_request_context

    async def count_context(*args, **kwargs):
        context_calls.append(kwargs["conversation_id"])
        return await build(*args, **kwargs)

    monkeypatch.setattr(chat, "build_customer_request_context", count_context)

    def turn(question, proposal, expected):
        proposals[question] = proposal
        answer = success(send(client, owner, conv, question))["assistant_message"]["content"]
        assert expected in answer, answer
        return answer

    turn("Show my latest order.", plan("order", "get_order", "latest"), "delivered")
    for question, expected in [
        ("What did I pay for it?", "19.99"), ("When did I place it?", "2026-11-25"),
        ("Has it been shipped?", "delivered"),
    ]:
        turn(question, plan("order", "get_order"), expected)
    turn("Would I be allowed to send it back?", plan("refund", "check_return_policy"), "cannot be determined")
    turn("Cancel it for me.", plan("order", "cancel_order"), "cannot be cancelled because its status is 'delivered'")
    turn(f"Show me {nonce}.", plan("product", "search_products", "none", parameters={"query": nonce}),
         "matching products")
    listing = state(conv)
    assert listing["active_product_id"] is None
    prices = {str(product): "₹21", str(other_product): "₹22"}
    assert set(listing["ordered_reference"][1]) == set(prices)
    turn("What does it cost?", plan("product", "search_products"), "Which product")
    turn("How much is the first product?", plan("product", "search_products", "reference", position=1),
         prices[listing["ordered_reference"][1][0]])
    turn(f"Show me SKU: {nonce}", plan("product", "search_products"), "21")
    with database() as conn:
        conn.execute("UPDATE public.products SET name=%s, price=27, stock=9 WHERE id=%s", (f"Running Shoes {nonce}", product))
        expected_count, = conn.execute("SELECT count(*) FROM public.products").fetchone()
    turn(f"Show me Running Shoes {nonce}", plan(
        "product", "search_products", "none", parameters={"query": f"Running Shoes {nonce}"},
    ), "Running Shoes")

    previous = app.state.chat_graph
    app.state.chat_graph = client.portal.call(chat_graph.ChatGraph, previous.pool)
    try:
        turn("What's its price now?", plan("product", "search_products"), "27")
        turn("How many are still available?", plan("product", "search_products"), "9")
        turn("Is it in stock?", plan("product", "search_products"), "in stock")
        turn("How many products are in the catalogue?", plan("product", "search_products"),
             f"{expected_count} matching catalogue products")
        assert state(conv)["active_product_id"] == str(product)
        turn("What about my order status?", plan("order", "get_order"), "delivered")
        turn("Pull up my open ticket.", plan("ticket", "get_ticket", "sole_open"), "Synthetic support")
        turn("What's its current status?", plan("ticket", "get_ticket"), "open")
        assert "PRIVATE_SENTINEL" not in turn(
            "Could I see the replies?", plan("ticket", "get_ticket", parameters={"include_messages": True}), "visible",
        )
        turn("When was it filed?", plan("ticket", "get_ticket"), "created")
    finally:
        app.state.chat_graph = previous

    current = state(conv)
    assert current["active_topic"] == "ticket"
    assert current["active_order_id"] == str(latest)
    assert current["active_product_id"] == str(product)
    assert current["active_ticket_id"] == str(ticket)
    assert current["conversation_summary"] == ["ticket", "order", "product"]
    assert len(current["recent_entities"]) == 4
    assert "authorization" not in current
    assert fake_providers.memory == fake_providers.embedded == []
    assert len(payloads) == len(proposals) - 1  # Labeled SKU fast path
    assert context_calls == [conv] * len(proposals)
    assert payloads[1]["context"]["active_entities"] == {"order": str(latest)}
    assert payloads[1]["context"]["previous_results"] == {"kind": "order", "ids": [str(latest)]}


def test_ordinal_slots_are_not_reindexed_and_recent_entities_are_bounded(client, customers, commerce, controlled):
    owner, _ = customers
    nonce, product, second_product, _, _, _, _ = commerce
    proposals, payloads = controlled
    conv = uuid4()
    listing = f"Show matching {nonce} products, limit 7"
    proposals[listing] = plan(
        "product", "search_products", "none", parameters={"query": f"matching {nonce}", "limit": 7},
    )
    with database() as conn:
        conn.execute("UPDATE public.products SET name=%s WHERE id=ANY(%s)", (f"matching {nonce}", [product, second_product]))
        extra = [
            conn.execute(
                "INSERT INTO public.products (sku,name,price,stock) VALUES (%s,%s,30,1) RETURNING id",
                (f"{nonce}-{i}", f"matching {nonce}"),
            ).fetchone()[0] for i in range(5)
        ]
    try:
        success(send(client, owner, conv, listing))
        initial = state(conv)
        kind, ids = initial["ordered_reference"]
        assert kind == "product_list" and len(ids) == 7
        assert initial["active_product_id"] is None
        assert [entry["id"] for entry in initial["recent_entities"]] == list(ids[:5])
        assert ids[0] in list(map(str, extra))
        with database() as conn:
            conn.execute("DELETE FROM public.products WHERE id=%s", (ids[0],))
        proposals["That first item, please"] = plan("product", "search_products", "reference", position=1)
        denied = success(send(client, owner, conv, "That first item, please"))["assistant_message"]
        assert denied["content"] == chat_tools.RESOURCE_UNAVAILABLE
        assert payloads[-1]["context"]["previous_results"]["ids"] == [None, *ids[1:]]
        proposals["Could you price the second one?"] = plan("product", "search_products", "reference", position=2)
        success(send(client, owner, conv, "Could you price the second one?"))
        selected = state(conv)
        assert selected["active_product_id"] == ids[1]
        assert [entry["id"] for entry in selected["recent_entities"]] == list(ids[1:5])
    finally:
        with database() as conn:
            conn.execute("DELETE FROM public.products WHERE id=ANY(%s)", (extra,))


def test_failed_candidate_cannot_replace_committed_context_or_win_replay(
    client, customers, commerce, controlled, monkeypatch,
):
    owner, other = customers
    _, _, _, latest, older, foreign, _ = commerce
    proposals, payloads = controlled
    conv, retry_key = uuid4(), uuid4()
    proposals["Show my latest order"] = plan("order", "get_order", "latest")
    success(send(client, owner, conv, "Show my latest order"))
    old_question = f"Show order {older}"
    persist = chat.persist_assistant

    async def fail_persistence(*args, **kwargs):
        raise chat._PersistenceError()

    with monkeypatch.context() as patch:
        patch.setattr(chat, "persist_assistant", fail_persistence)
        assert "persistence_failed" in send(client, owner, conv, old_question, key=retry_key).text
    proposals["How much was it?"] = plan("order", "get_order")
    success(send(client, owner, conv, "How much was it?"))
    assert payloads[-1]["context"]["active_entities"] == {"order": str(latest)}
    assert chat.persist_assistant is persist

    # Repairing an older unanswered send can return its result but cannot rewind the active head.
    first = success(send(client, owner, conv, old_question, key=retry_key))
    replay = success(send(client, owner, conv, old_question, key=retry_key))
    assert replay["assistant_message"] == first["assistant_message"]
    proposals[f"Is order {foreign} shipped?"] = plan("order", "get_order", "id", entity_id=foreign)
    assert success(send(client, owner, conv, f"Is order {foreign} shipped?"))["assistant_message"]["content"] == (
        chat_tools.RESOURCE_UNAVAILABLE
    )
    assert state(conv)["active_order_id"] == str(latest)
    assert send(client, other, conv, "How much was it?").status_code == 404
    other_conv = uuid4()
    proposals["Check its status"] = plan("order", "get_order", "id", entity_id=latest)
    isolated = success(send(client, owner, other_conv, "Check its status"))
    assert "19.99" not in isolated["assistant_message"]["content"]
    assert not payloads[-1]["context"].get("active_entities")
    assert state(other_conv)["active_order_id"] is None
    success(send(client, owner, other_conv, f"Show order {latest}"))
    assert state(other_conv)["active_order_id"] == str(latest)


def test_concurrent_send_busy_then_replay_does_not_reapply_transition(client, customers, commerce, controlled, monkeypatch):
    owner, _ = customers
    _, _, _, latest, _, _, _ = commerce
    proposals, payloads = controlled
    conv, key = uuid4(), uuid4()
    proposals["Show my latest order"] = plan("order", "get_order", "latest")
    original = chat_tools.execute_read
    entered, resume = Event(), Event()

    async def pause(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(resume.wait, 8)
        return await original(*args, **kwargs)

    monkeypatch.setattr(chat_tools, "execute_read", pause)
    with ThreadPoolExecutor(max_workers=1) as workers:
        first = workers.submit(send, client, owner, conv, "Show my latest order", key=key)
        try:
            assert entered.wait(8)
            assert send(client, owner, conv, "What was its total?").status_code == 409
        finally:
            resume.set()
        reply = success(first.result())
    snapshot = state(conv)
    assert success(send(client, owner, conv, "Show my latest order", key=key))["assistant_message"] == reply["assistant_message"]
    assert state(conv) == snapshot
    assert snapshot["recent_entities"] == [{"type": "order", "id": str(latest)}]
    assert len(payloads) == 1


def test_return_policy_elapsed_chain_has_no_context_provider_calls(
    client, customers, policy, fake_providers, controlled,
):
    owner, _ = customers
    conv = uuid4()
    proposals, payloads = controlled
    for index, question in enumerate((
        "What is the return policy?", "What about after five days?", "How about after ten days?",
    )):
        proposals[question] = plan("knowledge", "rag_query", "none") | {"follow_up_to_previous": index > 0}
        answer = success(send(client, owner, conv, question))["assistant_message"]
        assert answer["citations"][0]["document_id"] == str(policy[0])
    assert len(payloads) == len(fake_providers.embedded) == 3
    assert not fake_providers.memory
    assert payloads[-1]["context"]["active_topic"] == "return policy"
    assert state(conv)["active_topic"] == "return policy"


def test_active_entity_survives_api_process_restart(customers, commerce):
    owner, _ = customers
    _, _, _, _, older, _, _ = commerce
    conv = uuid4()
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    followup = "What was the recorded total on that purchase?"
    proposal = json.dumps(plan("order", "get_order"))
    worker = f"""
import json
from tests.browser_providers import BrowserProvider
from tests.run_phase8_browser import serve_api

def propose(self, instruction, payload, *args, **kwargs):
    request = json.loads(payload)
    assert request["question"] == {followup!r}
    assert request["context"]["active_entities"] == {{"order": {str(older)!r}}}
    return {proposal!r}

BrowserProvider.plan_request = propose
serve_api({port})
"""
    cmd = [sys.executable, "-B", "-c", worker]
    env = os.environ | {"E2E_BASE_URL": url, "GEMINI_API_KEY": ""}

    def request(question):
        return success(httpx.post(
            f"{url}/conversations/{conv}/messages", headers=user_headers(owner.access_token),
            json={"client_message_id": str(uuid4()), "message": question}, timeout=15,
        ))["assistant_message"]["content"]

    with server(cmd, env=env) as first:
        wait_for(f"{url}/health/db", first)
        assert "shipped" in request(f"Show order {older}")
        request("Thank you")  # There is no immediate transcript reference to fall back to.
    with server(cmd, env=env) as restarted:
        wait_for(f"{url}/health/db", restarted)
        assert "USD 19.99" in request(followup)
