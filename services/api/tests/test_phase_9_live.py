"""Opt-in Gemini memory acceptance. Only synthetic questions and evidence leave the stack."""

import os
import time
import uuid

import pytest

from app.core.config import get_settings
from app.core.observability import provider_metrics
from app.services.embeddings import EmbeddingError, create_gemini_provider
from app.services.rag_prompt import INSUFFICIENT_EVIDENCE_MESSAGE
from tests.test_phase_7_chat_integration import _parse_sse
from tests.test_phase_9_memory import customers, database, seed_pairs, send


pytestmark = [pytest.mark.live_provider, pytest.mark.isolated_rag_corpus]
_CONTENT = (
    "Customers may request a return within 30 calendar days after delivery. "
    "Returns requested after 30 days are not eligible."
)


@pytest.fixture(scope="module")
def live_policy():
    if os.environ.get("MEMORY_LIVE") != "1":
        pytest.skip("Phase 9 Gemini acceptance is opt-in")
    if not get_settings().gemini_api_key:
        pytest.skip("Gemini configuration unavailable")
    try:
        vector, = create_gemini_provider().embed_documents([_CONTENT])
    except EmbeddingError as exc:
        if exc.stage == "rate_limited":
            pytest.skip("Gemini rate limited during synthetic corpus embedding")
        pytest.skip(f"Gemini corpus embedding provider failure ({exc.stage})")
    with database() as conn:
        doc = conn.execute(
            "INSERT INTO public.documents(title,storage_path,visibility,status) "
            "VALUES ('Synthetic Phase 9 return policy','phase9/live.pdf','public','ready') RETURNING id",
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO public.document_chunks(document_id,chunk_index,content,embedding) "
            "VALUES (%s,0,%s,%s::extensions.vector)", (doc, _CONTENT, str(vector)),
        )
    try:
        yield str(doc)
    finally:
        with database() as conn:
            conn.execute("DELETE FROM public.documents WHERE id=%s", (doc,))


def _counters():
    counters = provider_metrics.snapshot().counters
    return {
        (name, tuple(sorted(row["labels"].items()))): row["value"]
        for name in ("chat_memory_steps_total", "provider_retry_exhausted_total", "provider_retry_calls_total")
        for row in counters.get(name, ())
    }


def _ask(client, user, conversation, question, document_id, *, summary=False):
    before = _counters()
    started = time.monotonic()
    response = send(client, user, conversation, question)
    elapsed = time.monotonic() - started
    events = dict(_parse_sse(response.text))
    assert response.status_code == 200, "Chat API rejected the synthetic request"
    outcomes = [
        (name, dict(labels), value - before.get((name, labels), 0))
        for (name, labels), value in _counters().items()
        if value != before.get((name, labels), 0)
    ]
    optional_calls = sum(
        count for name, labels, count in outcomes
        if name == "provider_retry_calls_total" and labels["operation"] in {"memory_rewrite", "memory_summary"}
    )
    generation_calls = sum(
        count for name, labels, count in outcomes
        if name == "provider_retry_calls_total" and labels["operation"] == "rag_generation"
    )
    print(
        f"Phase 9 synthetic send: {elapsed:.2f}s, optional provider calls: {optional_calls}, "
        f"generation provider calls: {generation_calls}"
    )
    steps = sorted(
        (labels["stage"], labels["outcome"]) for name, labels, count in outcomes
        if name == "chat_memory_steps_total" and count
    )
    print("Phase 9 memory steps: " + ", ".join(f"{stage}/{outcome}" for stage, outcome in steps))
    if any(labels.get("outcome") == "rate_limited" or labels.get("kind") == "rate_limited"
           for _, labels, _ in outcomes):
        pytest.skip("Gemini rate limited the synthetic chat send")
    if "error" in events:
        code = events["error"]["code"]
        if code in {"generation_unavailable", "generation_timeout", "provider_capacity"}:
            pytest.skip(f"Provider/transport failure during synthetic chat send ({code})")
        pytest.fail(f"Unexpected chat failure ({code})")
    for name, labels, _ in outcomes:
        if name == "chat_memory_steps_total" and labels["stage"] in {"rewrite", "summary_generate"}:
            if labels["outcome"] in {"failed", "timeout", "capacity"}:
                pytest.skip(f"Optional provider failure ({labels['stage']}/{labels['outcome']})")
    if summary:
        assert any(labels == {"stage": "summary_save", "outcome": "ok"} for _, labels, _ in outcomes)
    assistant = events["assistant_message"]
    print(f"Phase 9 synthetic answer: {assistant['content']!r}")
    if assistant["content"] == INSUFFICIENT_EVIDENCE_MESSAGE:
        print("Phase 9 semantic abstention: no grounded answer was produced.")
    assert "30" in assistant["content"], "Semantic failure: answer did not recover the policy deadline"
    assert {citation["document_id"] for citation in assistant["citations"]} == {document_id}
    return steps


def test_live_context_dependent_follow_up(client, customers, live_policy):
    owner, _ = customers
    conversation = uuid.uuid4()
    _ask(client, owner, conversation, "What is the return policy?", live_policy)
    steps = _ask(client, owner, conversation, "What if it has been 35 days?", live_policy)
    assert ("topic_corroborate", "ok") in steps


def test_live_summary_assisted_retrieval(client, customers, live_policy):
    owner, _ = customers
    conversation = uuid.uuid4()
    with database() as conn:
        seed_pairs(conn, owner.id, conversation, 11)
    _ask(client, owner, conversation, "What if it has been 35 days?", live_policy, summary=True)
