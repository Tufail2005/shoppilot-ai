"""One opt-in live pass; only synthetic fixtures reach the provider."""

import asyncio
import os
import time
import uuid

import httpx
import pytest

from app.core.config import get_settings
from app.core.observability import provider_metrics
from app.core.provider_concurrency import ProviderLimiters
from app.services import chat_intent
from app.services.generation import create_gemini_generation_provider
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE
from tests.test_phase_7_chat_integration import _parse_sse
from tests.test_phase_9_live import live_policy
from tests.test_phase_9_memory import customers, database, seed_pairs, send


pytestmark = [pytest.mark.live_provider, pytest.mark.isolated_rag_corpus]


@pytest.fixture
def transport_attempts(monkeypatch):
    if os.environ.get("AGENT_LIVE") != "1":
        pytest.skip("Phase 10 live acceptance is opt-in")
    if not get_settings().gemini_api_key:
        pytest.skip("Gemini configuration unavailable")
    attempts = []
    original = httpx.Client.send

    def count(client, request, *args, **kwargs):
        if request.url.host == "generativelanguage.googleapis.com":
            attempts.append(None)
        return original(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", count)
    return attempts


@pytest.mark.parametrize(("question", "expected", "scope"), [
    ("What is the shop's refund policy?", "knowledge", None),
    ("How long does delivery usually take?", "knowledge", None),
    ("How do support tickets work?", "knowledge", None),
    ("Are the brown boots in stock?", "product", "catalog"),
    ("How should I clean shoes?", "product", "general_information"),
    ("Thanks for helping. Where is my delivery?", "order", None),
    ("What's the status of my support ticket?", "ticket", None),
    ("Can you refund my order?", "refund", None),
    ("Hope your day is going well.", "chitchat", None),
])
def test_classifier_only(transport_attempts, question, expected, scope):
    provider = create_gemini_generation_provider()

    async def run():
        limiters = ProviderLimiters.from_settings(get_settings())
        try:
            return await chat_intent.classify(
                provider, limiters, question=question, history="{}",
                deadline_at=asyncio.get_running_loop().time() + 15,
            )
        finally:
            await limiters.aclose()

    started = time.monotonic()
    try:
        decision = asyncio.run(run())
    except chat_intent.HTTPException as exc:
        print(f"expected={expected} actual=none route=none logical=1 attempts={len(transport_attempts)} "
              f"latency={time.monotonic() - started:.2f}s provider_error={exc.status_code}")
        pytest.skip("Classifier provider failure; semantic result inconclusive")
    actual_scope = getattr(decision, "product_scope", None)
    print(f"expected={expected}/{scope} actual={decision.intent}/{actual_scope} "
          f"route=classifier_only logical=1 attempts={len(transport_attempts)} "
          f"latency={time.monotonic() - started:.2f}s response=none citations=none")
    assert (decision.intent, actual_scope) == (expected, scope), "Semantic classification failure"
    assert len(transport_attempts) == 1


def _counters():
    return {
        (name, tuple(sorted(row["labels"].items()))): row["value"]
        for name, rows in provider_metrics.snapshot().counters.items()
        for row in rows
    }


def _ask(client, owner, conversation, question, expected, document, attempts, *, logical, summary=False):
    before, transport_before, started = _counters(), len(attempts), time.monotonic()
    response = send(client, owner, conversation, question)
    elapsed = time.monotonic() - started
    events = dict(_parse_sse(response.text))
    deltas = [
        (name, dict(labels), count - before.get((name, labels), 0))
        for (name, labels), count in _counters().items()
        if count > before.get((name, labels), 0)
    ]
    operations = {labels["operation"]: count for name, labels, count in deltas
                  if name == "provider_retry_calls_total"}
    routes = [labels["route"] for name, labels, _ in deltas if name == "chat_agent_handler_total"]
    classified = [labels["outcome"] for name, labels, _ in deltas if name == "chat_intent_classification_total"]
    memory = [(labels["stage"], labels["outcome"]) for name, labels, _ in deltas
              if name == "chat_memory_steps_total"]
    assistant = events.get("assistant_message", {})
    citations = {item["document_id"] for item in assistant.get("citations", ())}
    print(f"question={question!r} expected={expected} intent/route={routes} classification={classified} "
          f"logical={operations} attempts={len(attempts) - transport_before} latency={elapsed:.2f}s "
          f"response={assistant.get('content')!r} citations={citations} memory={memory} error={events.get('error')}")
    provider_errors = {"provider_capacity", "generation_timeout", "generation_unavailable"}
    if events.get("error", {}).get("code") in provider_errors or any(
        stage in {"summary_generate", "rewrite"} and outcome in {"timeout", "capacity", "rate_limited", "failed"}
        for stage, outcome in memory
    ):
        pytest.skip("Gemini provider failure; semantic result inconclusive")
    assert response.status_code == 200 and "done" in events
    assert routes == [expected], "Semantic routing failure"
    if document:
        assert assistant["content"] != INSUFFICIENT_EVIDENCE_MESSAGE, "Supported policy question incorrectly abstained"
        assert "30" in assistant["content"] and citations == {document}
    else:
        assert citations == set()
        target = {"order": "You don't have any matching orders.", "refund": "I can’t approve or process", "chitchat": "You’re welcome!"}
        assert target[expected] in assistant["content"]
    if summary:
        assert ("summary_save", "ok") in memory and ("topic_corroborate", "ok") in memory
    assert sum(operations.values()) == logical


def test_same_conversation_live_routes(client, customers, transport_attempts, live_policy):
    owner, _ = customers
    conversation = uuid.uuid4()
    for question, route, document, count in [
        ("What is the return policy?", "knowledge", live_policy, 3),
        ("What if it has been 35 days?", "knowledge", live_policy, 4),
        ("Show me my orders.", "order", None, 1),
        ("Refund my most recent order.", "refund", None, 1),
        ("Thank you!", "chitchat", None, 0),
    ]:
        _ask(client, owner, conversation, question, route, document, transport_attempts, logical=count)


def test_same_send_summary_assisted_live(client, customers, transport_attempts, live_policy):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 11)
    _ask(client, owner, conversation, "What if it has been 35 days?", "knowledge", live_policy,
         transport_attempts, logical=5, summary=True)
