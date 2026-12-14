"""Bounded opt-in transport using the same PostgreSQL quota for API and worker."""

import json
import os
from uuid import UUID

from google import genai
from google.genai import types
import pytest

from app.core.provider_budget import SharedProviderBudget
from app.core.provider_retry import SDK_RETRY_ATTEMPTS_DISABLED, RetryPolicy
from app.services import chat_intent, conversation_memory, embeddings, generation, rag
from app.services.rag_prompt import build_rag_prompt
from app.ticket_worker import WorkerQuota

from .agent_contracts import LIVE_IDS
from .budget import Budget


RESERVATION = {"logical": 29, "http": 29, "estimated": 188972, "seconds": 460}


def live_budget():
    # structured_planner instruction + ApplicationCapability + JSON schema is ~13.5KB.
    return Budget(logical=29, http=29, estimated=188972, max_input=18000)


def require_dedicated_key(settings):
    if os.environ.get("PHASE15_LIVE") != "1" or os.environ.get("PHASE15_QUOTA_CONFIRMED") != "1":
        pytest.skip("Part 2 live evaluation requires explicit opt-in and confirmed disposable quota")
    key = os.environ.get("PHASE15_EVAL_GEMINI_KEY")
    if not key or not settings.gemini_api_key or key != settings.gemini_api_key.get_secret_value():
        pytest.fail("Part 2 live evaluation requires the dedicated evaluation credential")


def charge(instruction, schema, *parts):
    return 512 + sum(len(text.encode("utf-8")) for text in (instruction, str(schema), *parts))


def preflight(cases, corpus, fixture, budget):
    selected = [cases[key] for key in LIVE_IDS]
    chat = [case for case in selected if case.fixture == "chat"]
    turns = [turn for case in chat for turn in case.turns]
    documents = [doc for doc in corpus.documents if doc.id in fixture["live_corpus"]]
    if len(turns) != 6 or len(documents) != 2 or len(selected) != 6 or any(len(c.turns) > 2 for c in chat):
        budget.stop("live_inventory_drift")
    if any(len(turn.encode("utf-8")) > 3200 for turn in turns):
        budget.stop("evaluation_preflight_question_size")
    if any(not doc.ready or doc.visibility != "public" or "\n" in doc.text or not doc.text.isascii()
           for doc in documents):
        budget.stop("live_corpus_drift")
    identity = UUID(int=1)
    parts = [{"id": identity, "document_id": identity, "title": doc.title, "content": doc.text, "chunk_index": 0}
             for doc in documents]
    history = conversation_memory._serialize({
        "recent_questions": [max(turns, key=lambda text: len(text.encode()))], "stored_topics": [],
        "older_questions": [], "verified_reference_kind": "ticket_list",
    })
    biggest = max(turns, key=lambda text: len(text.encode()))
    stage1 = max(charge(chat_intent.INSTRUCTION, chat_intent.RESPONSE_FORMAT, turn, history) for turn in turns)
    stage2b = max(charge(chat_intent._SELECTION_INSTRUCTIONS[intent], schema,
                         json.dumps({"question": biggest, "reference_kind": "ticket_list"}, ensure_ascii=False)) + 1600
                  for intent, schema in chat_intent.SCOPED_FORMATS.items())
    rewrite = charge(conversation_memory._REWRITE_INSTRUCTION,
                     conversation_memory._TopicSelection.model_json_schema(),
                     conversation_memory._serialize({"candidates": [biggest] * 2, "question": biggest})) + 512
    prompt = build_rag_prompt(biggest, parts, topic_hint="return policy", chat_scope=True)
    final = charge(prompt.system_instruction, generation.RESPONSE_FORMAT,
                   prompt.question, prompt.sources_text, prompt.topic_hint or "") + 256
    ingest = max(len(embeddings._format_document_text(doc.text).encode()) + 512 for doc in documents)
    worker_question, = cases["W01"].turns
    worker_input = len(json.dumps({"subject": worker_question, "description": None, "latest_customer_reply": None},
                                  ensure_ascii=False).encode())
    worker_support = max(len(json.dumps({"question": worker_question, "quote": doc.text},
                                        ensure_ascii=False).encode()) for doc in documents)
    sizes = {"stage1": stage1, "stage2b": stage2b, "rewrite": rewrite, "generation": final, "ingestion": ingest,
             "worker_classification": worker_input + 2000, "worker_support": worker_support + 2000}
    for name, limit in {"stage1": 9000, "stage2b": 9000, "rewrite": 4000, "generation": 9000,
                        "ingestion": 4608, "worker_classification": 10000, "worker_support": 5500}.items():
        if sizes[name] > limit:
            budget.stop(f"evaluation_preflight_{name}")
    budget.reserve(**RESERVATION)
    return {**RESERVATION, "serialized_estimates": sizes, "live_ids": list(LIVE_IDS)}


def live_configuration(settings):
    def worker(dsn):
        model = settings.gemini_generation_model
        generation_permit = SharedProviderBudget(dsn, "generation", model)
        embedding_permit = SharedProviderBudget(dsn, "embedding", embeddings.EMBEDDING_MODEL)
        generation_permit.ensure_ready()
        embedding_permit.ensure_ready()
        client = genai.Client(api_key=settings.gemini_api_key.get_secret_value(), http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=SDK_RETRY_ATTEMPTS_DISABLED),
        ))
        policy = RetryPolicy(max_attempts=1)
        return (generation.GeminiGenerationProvider(client, model=model, timeout_seconds=10, retry_policy=policy,
                                                     shared_budget=generation_permit),
                embeddings.GeminiEmbeddingProvider(client, timeout_seconds=6, retry_policy=policy,
                                                    shared_budget=embedding_permit),
                WorkerQuota(3), client.close)

    return {"generation": rag.get_generation_provider, "embedding": rag.get_query_embedding_provider,
            "worker": worker}
