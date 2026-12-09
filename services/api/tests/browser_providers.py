"""Controlled providers for the disposable host and container browser suites."""

import json
import os
from pathlib import Path
import re

from app.repositories import admin_overview
from app.services import rag
from app.services.embeddings import get_embedding_provider


class BrowserProvider:
    def embed_query(self, texts, **_):
        return [[1.0] + [0.0] * 767 for _ in texts]

    embed_documents = embed_query

    def classify_intent(self, _instruction, question, _history, *_args, **_kwargs):
        return json.dumps({"intent": "order" if question in {
            "Show me my orders.", "Show me the first one.",
        } else "knowledge"})

    def plan_request(self, _instruction, payload, *_args, **_kwargs):
        question = json.loads(payload)["question"]
        if question == "Show me my orders.":
            return json.dumps({
                "intent": "order",
                "operation": "list_orders",
                "entity": {"type": "order", "selector": "none"},
                "parameters": {},
            })
        if question == "Show me the first one.":
            return json.dumps({
                "intent": "order",
                "operation": "get_order",
                "entity": {"type": "order", "selector": "reference", "position": 1},
                "parameters": {},
            })
        return json.dumps({
            "intent": "knowledge",
            "operation": "rag_query",
            "entity": {"type": "none", "selector": "none"},
            "parameters": {},
        })

    def generate_memory(self, _instruction, payload, _schema, _tokens, operation, **_):
        if operation == "memory_summary":
            return '{"topics":["return policy"]}'
        for index, text in enumerate(json.loads(payload)["candidates"]):
            if "return policy" in text.casefold():
                return json.dumps({"candidate_index": index, "topic": "return policy"})
        return '{"candidate_index":null,"topic":null}'

    def generate(self, _prompt, **_):
        return json.dumps({"outcome": "answer", "claims": [{
            "text": "The return window is 30 days.",
            "support": [{"source_number": 1, "quote": "within 30 days"}],
        }]})


def configure(app):
    if not re.fullmatch(r"shoppilot_phase610_[0-9a-f]{12}", os.environ["TEST_STACK_ID"]):
        raise RuntimeError("Browser fixtures require a disposable stack")
    app.dependency_overrides[rag.get_query_embedding_provider] = BrowserProvider
    app.dependency_overrides[rag.get_generation_provider] = BrowserProvider
    app.dependency_overrides[get_embedding_provider] = BrowserProvider
    if failure_flag := os.environ.get("E2E_OVERVIEW_FAILURE_FLAG"):
        read_overview = admin_overview.snapshot

        async def overview_with_timeout(cursor, actor):
            if Path(failure_flag).is_file():
                await cursor.execute("select pg_sleep(3)")
            return await read_overview(cursor, actor)

        admin_overview.snapshot = overview_with_timeout
    for middleware in app.user_middleware:
        if "allow_origins" in middleware.kwargs:
            middleware.kwargs["allow_origins"] = [os.environ["E2E_BASE_URL"]]


if __name__ == "__main__":
    import uvicorn
    from app.main import app

    configure(app)
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning", proxy_headers=False)
