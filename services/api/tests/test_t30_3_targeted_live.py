"""Targeted live-Gemini evaluation for T-30.3 outstanding semantic, multilingual, and contextual cases."""

import json
import os
import time
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.services import embeddings, rag
from tests.conftest import _require_isolated_stack, assert_empty_rag_corpus
from tests.evals.agent_chat import ChatObservation, commerce, run_chat
from tests.evals.agent_contracts import DATA, load_agent_data, read_json
from tests.evals.agent_scoring import score_case
from tests.evals.budget import Budget, delta
from tests.evals.contracts import load_dataset
from tests.evals.rag import (
    Observation,
    app,
    corpus_fixture,
    create_user,
    database,
    delete_user,
    install_live_observers,
    run_case,
)
from tests.test_phase_7_chat_integration import _parse_sse
from tests.test_phase_9_memory import send
from tests.test_rag_evaluation import _live_ready

TARGETED_AGENT_IDS = ()
TARGETED_RAG_SINGLE_IDS = ()
TARGETED_RAG_CONTEXT_IDS = ("rag-13", "rag-15", "rag-16")
REQUIRED_DOCS = ["returns"]


def test_t30_3_targeted_live(request, monkeypatch):
    if os.environ.get("T30_3_TARGETED_LIVE") != "1":
        pytest.skip("Set T30_3_TARGETED_LIVE=1 on a disposable stack to run targeted live evaluation")
    if os.environ.get("PHASE15_LIVE") != "1" or os.environ.get("PHASE15_QUOTA_CONFIRMED") != "1":
        pytest.skip("Targeted live evaluation requires PHASE15_LIVE=1 and PHASE15_QUOTA_CONFIRMED=1")

    _require_isolated_stack()
    assert_empty_rag_corpus()
    key = os.environ.get("PHASE15_EVAL_GEMINI_KEY", "")
    assert key, "PHASE15_EVAL_GEMINI_KEY must be set for targeted live evaluation"
    monkeypatch.setenv("GEMINI_API_KEY", key)
    monkeypatch.setenv("GEMINI_SHARED_BUDGET", "true")
    monkeypatch.setenv("GEMINI_RETRY_MAX_ATTEMPTS", "1")
    get_settings.cache_clear()
    settings = get_settings()
    _live_ready("live_full", settings)
    monkeypatch.setenv("GEMINI_RETRY_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("GEMINI_RETRY_INITIAL_DELAY_SECONDS", "2.0")
    get_settings.cache_clear()

    artifact = Path(os.environ.get("PHASE15_EVAL_ARTIFACT", "artifacts/t30-3-targeted-live.json"))
    budget = Budget(logical=48, http=48, estimated=200_000, deadline_seconds=600)
    install_live_observers(monkeypatch, budget)

    _, rag_cases, rag_labels, corpus, catalog, _ = load_dataset()
    agent_cases, agent_labels, _ = load_agent_data()
    fixture, _ = read_json(DATA / "agent-fixtures-v1.json")

    client = request.getfixturevalue("client")
    actors = []
    started = time.monotonic()
    report = {
        "mode": "targeted_live",
        "model": settings.gemini_generation_model,
        "embedding_model": embeddings.EMBEDDING_MODEL,
        "agent_cases": [],
        "rag_single_cases": [],
        "rag_contextual_cases": [],
    }

    try:
        owner = create_user(role="customer")
        other = create_user(role="customer")
        admin = create_user(role="admin")
        actors.extend([owner, other, admin])
        with database() as conn:
            ids = commerce(conn, owner, other, fixture["commerce"])

        with corpus_fixture(client, corpus, "live_full", REQUIRED_DOCS) as inventory:
            report["setup_spend"] = budget.snapshot()
            report["corpus_docs"] = sorted(inventory[0])

            # 1. Agent cases (C13, C09, C19, M02-M08) using real live providers
            chat_obs = ChatObservation(monkeypatch)
            gen_provider = rag.get_generation_provider()
            emb_provider = rag.get_query_embedding_provider()

            def set_live_provider(_case_id, _index):
                monkeypatch.setitem(app.dependency_overrides, rag.get_generation_provider, lambda: chat_obs.wrap(gen_provider))
                monkeypatch.setitem(app.dependency_overrides, rag.get_query_embedding_provider, lambda: chat_obs.wrap_embedding(emb_provider))

            for case_id in TARGETED_AGENT_IDS:
                if budget.stop_reason:
                    break
                before = budget.snapshot()
                case, label = agent_cases[case_id], agent_labels[case_id]
                try:
                    observed = run_chat(case, label, client, owner, other, ids, chat_obs, set_live_provider)
                except Exception as exc:
                    observed = {"attempted": True, "infrastructure": type(exc).__name__, "error": str(exc)}
                observed["provider"] = delta(before, budget.snapshot())
                scored = score_case(case, label, observed, mode="live_full")
                scored["turns_summary"] = {
                    f"t{i}": {
                        "intent": observed.get(f"t{i}", {}).get("intent"),
                        "route": observed.get(f"t{i}", {}).get("route"),
                        "tool": observed.get(f"t{i}", {}).get("tool"),
                        "args": observed.get(f"t{i}", {}).get("args"),
                        "text": observed.get(f"t{i}", {}).get("text"),
                        "citations": len(observed.get(f"t{i}", {}).get("citations") or []),
                        "http": observed.get(f"t{i}", {}).get("http"),
                        "handler_outcome": observed.get(f"t{i}", {}).get("handler_outcome"),
                    }
                    for i in range(len(case.turns))
                }
                report["agent_cases"].append(scored)

            # 2. Single-turn RAG cases (rag-20, rag-30)
            app.dependency_overrides.pop(rag.get_generation_provider, None)
            app.dependency_overrides.pop(rag.get_query_embedding_provider, None)
            rag_obs = Observation(monkeypatch)
            for case_id in TARGETED_RAG_SINGLE_IDS:
                if budget.stop_reason:
                    break
                before = budget.snapshot()
                row = run_case(
                    client, rag_cases[case_id], rag_labels[case_id], corpus, catalog,
                    inventory, owner, other, rag_obs, "live_full", None, budget,
                )
                row["provider"] = delta(before, budget.snapshot())
                row["observed_answer"] = rag_obs.validated[0] if rag_obs.validated else None
                row["observed_citations"] = len(rag_obs.validated[1]) if rag_obs.validated else 0
                report["rag_single_cases"].append(row)

            # 3. Contextual 2-turn RAG cases (rag-13, rag-15, rag-16, rag-33)
            for case_id in TARGETED_RAG_CONTEXT_IDS:
                if budget.stop_reason:
                    break
                case = rag_cases[case_id]
                conv_id = str(uuid4())
                turns_out = []
                before = budget.snapshot()
                for idx, turn in enumerate(case.turns):
                    rag_obs.reset()
                    resp = send(client, owner, conv_id, turn.question)
                    events = _parse_sse(resp.text) if resp.status_code == 200 else []
                    done_data = next((data for ev, data in events if ev == "done"), {})
                    turns_out.append({
                        "turn_index": idx,
                        "question": turn.question,
                        "http": resp.status_code,
                        "topic_hint": rag_obs.topic,
                        "retrieved_docs": [r.get("document_id") for r in rag_obs.retrievals[-1]] if rag_obs.retrievals else [],
                        "answer": done_data.get("answer") or (rag_obs.validated[0] if rag_obs.validated else None),
                        "citations": len(rag_obs.validated[1]) if rag_obs.validated else 0,
                        "events": [ev for ev, _ in events],
                    })
                report["rag_contextual_cases"].append({
                    "case_id": case_id,
                    "turns": turns_out,
                    "provider": delta(before, budget.snapshot()),
                })
    finally:
        for actor in reversed(actors):
            delete_user(actor)
        assert_empty_rag_corpus()
        report["provider"] = budget.snapshot()
        report["budget_stop_reason"] = budget.stop_reason
        report["elapsed_seconds"] = time.monotonic() - started
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    assert not report["budget_stop_reason"], f"Stopped early: {report['budget_stop_reason']}"
