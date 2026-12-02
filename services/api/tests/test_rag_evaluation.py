"""Explicit disposable-stack entry point for the Phase 15 RAG evaluations."""

import os
import time
from itertools import cycle
from pathlib import Path

import httpx
import pytest

from app.core.config import get_settings
from app.core.provider_budget import SharedProviderBudget
from app.core.provider_retry import ProviderCallError
from app.services import embeddings, rag
from tests.conftest import _require_isolated_stack, assert_empty_rag_corpus
from tests.evals.budget import (
    DEADLINE_SECONDS, LIVE_IDS, MAX_CASES, MAX_ESTIMATED, MAX_HTTP, MAX_LOGICAL, Budget, BudgetStop, delta,
)
from tests.evals.contracts import load_dataset
from tests.evals.rag import (
    ControlledProvider, Observation, app, corpus_fixture, create_user, database, delete_user, deny_gemini,
    empty_case, install_live_observers, run_case,
)
from tests.evals.report import build_report, finish, write_report
from tests.evals.scoring import ranked_metrics


def _live_ready(mode, settings):
    if mode == "offline_seeded":
        return
    if os.environ.get("PHASE15_LIVE") != "1" or os.environ.get("PHASE15_QUOTA_CONFIRMED") != "1":
        pytest.skip("Live evaluation requires explicit opt-in and confirmed disposable quota")
    if not settings.gemini_api_key or not settings.gemini_shared_budget or settings.gemini_retry_max_attempts != 1:
        pytest.fail("Provide the evaluation credential, shared admission and exactly one application attempt")
    for group, model in (("embedding", embeddings.EMBEDDING_MODEL),
                         ("generation", settings.gemini_generation_model)):
        quota = os.environ.get(f"PHASE15_EVAL_{group.upper()}_LIMITS", "").split(",")
        if len(quota) != 4 or not all(item.isascii() and item.isdecimal() and int(item) > 0 for item in quota):
            pytest.fail(f"Provide reviewed {group} RPM, TPM, RPD and occupancy as four positive integers")
        with database() as conn:
            conn.execute(
                "insert into shoppilot_guardrail.provider_budget(quota_group,model,rpm,tpm,rpd,max_active) "
                "values (%s,%s,%s,%s,%s,%s)",
                (group, model, *(int(item) for item in quota)),
            )
        if group == "generation" and mode == "live_embeddings":
            continue
        SharedProviderBudget(str(settings.database_url), group, model).ensure_ready()


def _worst_case(selected, documents, mode, *, include_setup=True):
    """Budget the frozen one-chunk documents and the actual operation families."""
    # Document bytes include conservative format/request overhead; generation
    # reserves the full synthetic corpus rather than expected retrieval hits.
    corpus_bytes = sum(len((doc.title + doc.text).encode()) + 128 for doc in documents)
    batches = (sum(doc.ready for doc in documents) if mode == "live_full" else 1) if include_setup else 0
    operations = batches
    estimated = corpus_bytes + batches * 768 if batches else 0
    # Reserve both permit round trips as well as the capped SDK timeout.
    seconds = batches * 10
    for case in selected:
        turns = len(case.turns) if mode == "live_full" else 1
        for index in range(turns):
            query_bytes = len(case.turns[index].question.encode())
            operations += 1
            estimated += 512 + max(query_bytes + 128, 3456 if case.entrypoint == "chat_sse" else 0)
            seconds += 10
            if mode == "live_full":
                operations += 1
                estimated += corpus_bytes + query_bytes + 5000
                seconds += 16
                if case.entrypoint == "chat_sse":
                    operations += 3  # classify, possible rewrite, possible summary
                    estimated += 16_000
                    seconds += 3 * 16
    return {"logical_operations": operations, "http_attempts": operations,
            "estimated_input_charge": estimated, "seconds": seconds}


@pytest.mark.parametrize("mode", ["offline_seeded", "live_embeddings", "live_full"])
def test_rag_evaluation(mode, request, monkeypatch):
    selected_mode = os.environ.get("PHASE15_EVAL_MODE")
    if selected_mode != mode:
        pytest.skip("Select an evaluation mode using the disposable runner")
    dataset, cases, labels, corpus, catalog, digests = load_dataset()
    _require_isolated_stack()
    assert_empty_rag_corpus()
    artifact = os.environ.get("PHASE15_EVAL_ARTIFACT")
    if not artifact:
        pytest.fail("Set an explicit local artifact path")
    settings = get_settings()
    budget = Budget()
    offline = mode == "offline_seeded"
    selected = list(cases if offline else LIVE_IDS)
    if mode == "live_embeddings":
        selected = [key for key in selected if cases[key].entrypoint == "rag_http"]
    assert selected and all(mode in cases[key].modes for key in selected)
    assert offline or len(selected) <= MAX_CASES
    fixture_docs = corpus.documents if offline else [doc for doc in corpus.documents if doc.id != "conflict"]
    report = build_report(dataset, corpus, digests, mode, selected, {
        "generation": "controlled" if offline else None if mode == "live_embeddings" else settings.gemini_generation_model,
        "embedding": "controlled" if offline else embeddings.EMBEDDING_MODEL,
        "dimensions": embeddings.EMBEDDING_DIMENSIONS, "retrieval_top_k": 5,
        "max_cosine_distance": settings.rag_max_cosine_distance,
        "retry_max_attempts": None if offline else 1,
        "embedding_timeout_seconds": None if offline else settings.gemini_embedding_timeout_seconds,
        "generation_timeout_seconds": None if offline else settings.gemini_generation_timeout_seconds,
    })
    report["budget_limits"] = None if offline else {
        "cases": MAX_CASES, "logical_operations": MAX_LOGICAL, "http_attempts": MAX_HTTP,
        "estimated_input_charge": MAX_ESTIMATED, "deadline_seconds": DEADLINE_SECONDS,
    }
    report["setup_spend"] = budget.snapshot()
    observation = Observation(monkeypatch)
    fake = ControlledProvider(corpus) if offline else None
    if offline:
        deny_gemini(monkeypatch)
        monkeypatch.setitem(app.dependency_overrides, rag.get_query_embedding_provider, lambda: fake)
        monkeypatch.setitem(app.dependency_overrides, rag.get_generation_provider, lambda: fake)
    elif mode == "live_embeddings":
        fixture_fake = ControlledProvider(corpus)
        monkeypatch.setitem(app.dependency_overrides, rag.get_generation_provider, lambda: fixture_fake)
    actors = []
    setup_finished = False
    started = time.monotonic()
    infrastructure_error = None
    try:
        _live_ready(mode, settings)
        if not offline:
            worst = _worst_case([cases[key] for key in selected], fixture_docs, mode)
            report["preflight"] = worst
            budget.reserve(worst["logical_operations"], worst["http_attempts"],
                           worst["estimated_input_charge"], worst["seconds"])
            install_live_observers(monkeypatch, budget)
        client = request.getfixturevalue("client")
        for role in ("customer", "customer", "customer", "customer", "admin"):
            actors.append(create_user(role=role))
        *customers, other, admin = actors
        customer_pool = cycle(customers)
        fixture_started = time.monotonic()
        with corpus_fixture(client, corpus, mode, [doc.id for doc in fixture_docs]) as inventory:
            report["performance"] = {"fixture_setup_seconds": time.monotonic() - fixture_started}
            report["setup_spend"] = budget.snapshot()
            report["fixture_documents"] = inventory[0]
            report["fixture_evidence"] = inventory[1]
            report["evidence_mapping_errors"] = inventory[3]
            setup_finished = True
            for key in selected:
                case, label = cases[key], labels[key]
                if budget.stop_reason:
                    break
                if not offline:
                    worst = _worst_case([case], fixture_docs, mode, include_setup=False)
                    budget.reserve(worst["logical_operations"], worst["http_attempts"],
                                   worst["estimated_input_charge"], worst["seconds"])
                before = budget.snapshot()
                row = run_case(client, case, label, corpus, catalog, inventory,
                               admin if case.actor == "admin" else next(customer_pool), other,
                               observation, mode, fake, budget)
                row["provider"] = delta(before, budget.snapshot())
                if budget.stop_reason:
                    row["findings"].append(budget.stop_reason)
                    if row["failure_kind"] != "security":
                        row.update(status="inconclusive", failure_kind="infrastructure")
                    row["metrics"] = empty_case(case, label, mode)["metrics"]
                if mode == "live_embeddings" and row["status"] != "inconclusive":
                    row["actual_outcome"] = "retrieval_only"
                    row["metrics"] = {name: value for name, value in row["metrics"].items()
                                      if name.startswith(("chunk_", "document_", "required_evidence_", "unauthorized_"))}
                    if row["failure_kind"] != "security":
                        row.update(status="pass", failure_kind=None)
                report["semantic_review_queue"].extend(row.pop("review_queue"))
                report["cases"].append(row)
    except BudgetStop as exc:
        infrastructure_error = str(exc)
    except Exception as exc:
        infrastructure_error = budget.stop_reason or type(exc).__name__
        if offline or not budget.stop_reason:
            raise
    finally:
        if not setup_finished:
            report["setup_spend"] = budget.snapshot()
        try:
            for actor in reversed(actors):
                delete_user(actor)
            if actors:
                assert_empty_rag_corpus()
            report["fixture_cleanup"] = "verified_empty_corpus" if actors else "no_fixtures_created"
        except Exception:
            report["fixture_cleanup"] = "failed"
            raise
        finally:
            completed = {row["case_id"] for row in report["cases"]}
            for key in selected:
                if key not in completed:
                    row = empty_case(cases[key], labels[key], mode)
                    row.update(findings=[infrastructure_error or budget.stop_reason or "unexecuted"],
                               failure_kind="infrastructure")
                    report["cases"].append(row)
            report["provider"] = budget.snapshot()
            report["budget_stop_reason"] = budget.stop_reason
            report["elapsed_seconds"] = time.monotonic() - started
            if os.environ.get("PHASE15_SMOKE_FAIL") == "1" and offline:
                observed = ranked_metrics(["irrelevant"], {"required"})["recall"]
                report["smoke_control"] = {
                    "status": "fail" if observed["value"] != 1 else "pass",
                    "failed_assertion": "deliberate_recall_mismatch", "metric": observed,
                }
            finish(report)
            write_report(Path(artifact), report)
    if report.get("smoke_control", {}).get("status") == "fail":
        pytest.fail("Deliberate scorer mismatch recorded in the evaluation artifact")
    assert report["security_gate"] != "fail"
    assert not any("invalid_published_citation" in row["findings"] for row in report["cases"])
    if offline:
        assert report["security_gate"] == "pass"
        assert report["provider"]["http_attempts"] == 0
        assert len(report["cases"]) == 48


def test_controlled_phase15_provider_admission(monkeypatch):
    if os.environ.get("PHASE15_EVAL_MODE") != "offline_seeded":
        pytest.skip("Run the controlled transport check in disposable offline evaluation")
    _require_isolated_stack()
    _, cases, _, corpus, _, _ = load_dataset()
    selected = [cases[key] for key in LIVE_IDS]
    worst = _worst_case(selected, [doc for doc in corpus.documents if doc.id != "conflict"], "live_full")
    assert worst["logical_operations"] > sum(len(case.turns) * 2 for case in selected)
    Budget().reserve(worst["logical_operations"], worst["http_attempts"],
                     worst["estimated_input_charge"], worst["seconds"])
    settings = get_settings()
    model = "phase15-synthetic-admission"
    with monkeypatch.context() as isolated:
        unpermitted = Budget()
        install_live_observers(isolated, unpermitted)
        with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("transport ran"))) as client:
            with pytest.raises(BudgetStop, match="transport_without_unused_shared_permit"):
                client.post("https://generativelanguage.googleapis.com/synthetic")
        assert unpermitted.http == 0
    budget = Budget()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, request=request))
    install_live_observers(monkeypatch, budget)
    with database() as conn:
        conn.execute(
            "insert into shoppilot_guardrail.provider_budget(quota_group,model,rpm,tpm,rpd,max_active) "
            "values ('generation',%s,2,10000,1,1)", (model,)
        )
    admission = SharedProviderBudget(str(settings.database_url), "generation", model)
    try:
        with httpx.Client(transport=transport) as client:
            def attempt():
                return client.post("https://generativelanguage.googleapis.com/synthetic")

            assert admission.call(attempt, input_bytes=100, deadline_at=budget.deadline,
                                  cancel_event=None).status_code == 200
            with pytest.raises(ProviderCallError):
                admission.call(attempt, input_bytes=100, deadline_at=budget.deadline, cancel_event=None)
        assert budget.logical == 2 and budget.http == 1
        assert budget.estimated == 1224 and budget.admitted_estimated == 612
        assert budget.stop_reason == "provider_admission_rate_limited"
        assert budget.retry_after > 0
    finally:
        with database() as conn:
            conn.execute("delete from shoppilot_guardrail.provider_budget where model=%s", (model,))


def test_offline_transport_refuses_gemini_with_configured_key(monkeypatch):
    if os.environ.get("PHASE15_EVAL_MODE") != "offline_seeded":
        pytest.skip("Run the offline transport check in disposable evaluation")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-test-credential")
    deny_gemini(monkeypatch)
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("transport ran"))) as client:
        with pytest.raises(AssertionError, match="non-loopback"):
            client.post("https://generativelanguage.googleapis.com/synthetic")


def test_disposable_pdf_ingestion_preserves_frozen_evidence(request, monkeypatch):
    if os.environ.get("PHASE15_EVAL_MODE") != "offline_seeded":
        pytest.skip("Run the PDF setup check in disposable offline evaluation")
    _, _, _, corpus, _, _ = load_dataset()
    _require_isolated_stack()
    deny_gemini(monkeypatch)
    client = request.getfixturevalue("client")

    class EmbeddingStub:
        def embed_documents(self, texts, **_):
            return [[1.0] + [0.0] * (embeddings.EMBEDDING_DIMENSIONS - 1) for _ in texts]

    monkeypatch.setitem(app.dependency_overrides, embeddings.get_embedding_provider, EmbeddingStub)
    with corpus_fixture(client, corpus, "live_full", ["returns"]) as inventory:
        assert set(inventory[0]) == {"returns"}
        assert set(inventory[1]) == {"return-window", "return-endpoint"}
        assert not inventory[3]
    assert_empty_rag_corpus()
