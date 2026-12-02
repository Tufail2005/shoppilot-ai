"""Phase 15 scorer and contract controls; run without an application stack."""

from collections import Counter
from types import SimpleNamespace

import pytest

from tests.evals import budget as limits
from tests.evals.budget import Budget, BudgetStop, delta
from tests.evals.contracts import DATA, digest, indexed, load_dataset, read_json, validate_join
from tests.evals.report import finish, write_report
from tests.evals.scoring import (
    acknowledges_conflict, aggregate, evidence_coverage, map_anchor, ranked_metrics, retrieval_metrics,
    review_claim, score_answer,
)


@pytest.fixture
def frozen():
    return load_dataset()


def test_frozen_inventory(frozen):
    _, cases, labels, corpus, _, digests = frozen
    assert Counter(case.partition for case in cases.values()) == {
        "development": 12, "regression": 8, "held_out": 20, "security": 8,
    }
    assert len(corpus.documents) == 10
    assert set(key for key, case in cases.items() if "live_full" in case.modes) == set(limits.LIVE_IDS)
    assert labels["rag-30"].expected_outcome == "abstain"
    assert set(digests) == {"input", "labels", "corpus", "claim_review_controls"}


@pytest.mark.parametrize("raw", [b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":1e999}',
                                b'{"x":"\\ud800"}', b'\xff', b" " * (256 * 1024 + 1)],
                         ids=["duplicate", "nan", "overflow", "surrogate", "invalid-utf8", "oversized"])
def test_bad_json_rejected(tmp_path, raw):
    path = tmp_path / "bad.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        read_json(path)


@pytest.mark.parametrize("change", [
    {"actor": "ai"}, {"fixture_ref": "missing"}, {"turns": []}, {"partition": "security"},
    {"entrypoint": "invalid"}, {"unexpected": 1}, {"modes": ["offline_seeded", "offline_seeded"]},
])
def test_bad_case_rejected(frozen, change):
    dataset, cases, labels, corpus, facts, _ = frozen
    with pytest.raises(ValueError):
        original = cases["rag-01"]
        changed = type(original).model_validate({**original.model_dump(), **change})
        validate_join(dataset.model_copy(update={"cases": [changed, *list(cases.values())[1:]]}),
                      SimpleNamespace(dataset_id="rag", dataset_version="1.0.0",
                                      facts=list(facts.values()), labels=list(labels.values())), corpus)


@pytest.mark.parametrize("problem", ["duplicate_case", "duplicate_fact", "duplicate_anchor",
                                    "missing_labels", "version", "contradiction", "prerequisite"])
def test_join_rejects_inconsistent_contracts(frozen, problem):
    dataset, cases, labels, corpus, facts, _ = frozen
    gold = SimpleNamespace(dataset_id="rag", dataset_version="1.0.0",
                           facts=list(facts.values()), labels=list(labels.values()))
    if problem == "duplicate_case":
        dataset.cases.append(next(iter(cases.values())))
    elif problem == "duplicate_fact":
        gold.facts.append(next(iter(facts.values())))
    elif problem == "duplicate_anchor":
        corpus.anchors.append(corpus.anchors[0])
    elif problem == "missing_labels":
        gold.labels.pop()
    elif problem == "version":
        gold.dataset_version = "2.0.0"
    elif problem == "contradiction":
        labels["rag-01"].forbidden_document_ids = ["returns"]
    else:
        labels["rag-33"].prerequisites[0].required_fact_ids = ["unknown"]
    with pytest.raises(ValueError):
        validate_join(dataset, gold, corpus)


def test_ranked_formula_and_distinct_document_projection():
    gold = {"a", "b"}
    values = ranked_metrics(["noise", "noise", "a"], gold)
    assert values["recall"]["value"] == 0.5
    assert values["precision"]["value"] == 0.2
    assert values["mrr"]["value"] == 1 / 3
    assert values["hit_rate"]["value"] == 1
    assert ranked_metrics(["noise", "noise", "a"], gold, distinct=True)["mrr"]["value"] == 0.5
    assert ranked_metrics(["a", "b"], gold)["recall"]["value"] == 1
    assert ranked_metrics(["irrelevant"], gold)["mrr"]["value"] == 0
    assert ranked_metrics([], gold)["mrr"]["value"] == 0
    no_gold = ranked_metrics([], set())
    assert no_gold["recall"]["value"] is None
    assert no_gold["precision"]["value"] == 0
    assert no_gold["no_gold_candidates"]["value"] == 0


def test_equivalent_anchors_and_packing(frozen):
    _, _, labels, _, _, _ = frozen
    mapping = {"return-window": "chunk-a", "return-endpoint": "chunk-b"}
    assert evidence_coverage([list(mapping)], {"chunk-b"}, mapping)["value"] == 1
    output = retrieval_metrics([{"id": "wrong-chunk", "document_id": "doc"}], [],
                               labels["rag-03"], {"returns": "doc"}, mapping)
    assert output["document_hit_rate"]["value"] == 1
    assert output["chunk_hit_rate"]["value"] == 0
    output = retrieval_metrics([{"id": "chunk-b", "document_id": "doc"}], [],
                               labels["rag-03"], {"returns": "doc"}, mapping)
    assert output["required_evidence_retrieval"]["value"] == 1
    assert output["required_evidence_prompt"]["value"] == 0
    output = retrieval_metrics([{"id": "chunk-a", "document_id": "doc"}], [],
                               labels["rag-03"], {"returns": "doc"}, {"return-window": "chunk-a"})
    assert output["chunk_recall"]["value"] is None
    assert output["document_recall"]["value"] == 1


def test_anchor_rejects_unreviewed_chunk_changes(frozen):
    _, _, _, corpus, _, _ = frozen
    anchor = indexed(corpus.anchors)["return-window"]
    doc = indexed(corpus.documents)["returns"]
    good = {"id": "current", "content": doc.text, "chunk_index": 0}
    assert map_anchor(anchor, [good]) == "current"
    assert map_anchor(anchor, [good, {**good, "id": "copy"}]) is None
    assert map_anchor(anchor, [{**good, "content": anchor.span}]) is None


def test_frozen_semantic_controls(frozen):
    _, _, _, corpus, facts, _ = frozen
    controls, identity = read_json(DATA / "claim-review-v1.json")
    assert identity == digest((DATA / "claim-review-v1.json").read_bytes())
    assert "independent human review pending" in controls["provenance"]
    for control in controls["controls"]:
        decision = review_claim(control["text"], [{"anchors": control["anchors"]}],
                                [facts[control["fact_id"]]], [], indexed(corpus.anchors))
        assert decision["verdict"] == control["expected"], control["id"]
        assert decision["provenance"] == "deterministic-scoring-rules-v1"


def test_answer_outcomes_and_unknowns(frozen):
    _, _, labels, corpus, facts, _ = frozen
    gold = labels["rag-01"]
    anchors = indexed(corpus.anchors)
    correct = review_claim(facts["deadline"].proposition, [{"anchors": ["return-window"]}],
                           [facts["deadline"]], [], anchors)
    wrong = review_claim(facts["deadline"].proposition, [{"anchors": ["delivery-window"]}],
                         [facts["deadline"]], [], anchors)
    pending = review_claim("Storage should be below room temperature.", [], [], [], anchors)
    assert score_answer(gold, "answer", [correct])[0] == "pass"
    assert score_answer(gold, "answer", [correct, wrong])[0] == "fail"
    assert score_answer(gold, "answer", [correct, pending])[0] == "inconclusive"
    _, metrics, counts = score_answer(gold, "clarify", [])
    assert counts["missing_required"] == ["deadline"]
    assert metrics["unnecessary_clarification"]["value"] == 1
    assert score_answer(labels["rag-28"], "abstain", [])[0] == "pass"
    assert score_answer(labels["rag-30"], "abstain", [], uncertainty=False)[0] == "fail"


def test_conflict_acknowledgment_requires_both_sources(frozen):
    _, _, labels, _, _, _ = frozen
    label = labels["rag-30"]
    proposal = SimpleNamespace(claims=[SimpleNamespace(text=label.must_acknowledge_unknown)])
    assert not acknowledges_conflict(proposal, [[{"anchors": ["warranty-terms"]}]], label)
    assert acknowledges_conflict(proposal, [[{"anchors": ["warranty-terms"]},
                                             {"anchors": ["conflicting-term"]}]], label)


def test_budget_counts_setup_prerequisite_and_zero_attempt_denial(monkeypatch):
    budget = Budget()
    budget.operation(100)  # corpus embedding setup
    budget.attempt()
    before = budget.snapshot()
    budget.operation(20)  # prerequisite logical operation denied by admission
    spend = delta(before, budget.snapshot())
    assert spend["logical_operations"] == 1 and spend["http_attempts"] == 0
    assert spend["admission_estimated_input_charge"] == 532
    assert spend["provider_reported_input_tokens"] is None
    monkeypatch.setattr(limits, "MAX_LOGICAL", 2)
    with pytest.raises(BudgetStop, match="evaluation_budget"):
        budget.operation(1)
    assert budget.logical == 2


def test_coverage_does_not_imply_quality_and_preserves_partial_artifact(tmp_path):
    rows = [
        {"case_id": key, "mode": "live_full", "status": "fail" if index < 8 else "skipped",
         "category": "factual", "partition": "held_out", "severity": "standard",
         "security": {"example": "pass"}, "metrics": {}}
        for index, key in enumerate(limits.LIVE_IDS)
    ]
    report = {"cases": rows, "selected_cases": list(limits.LIVE_IDS), "mode": "live_full"}
    finish(report)
    assert report["coverage"]["live_minimum_met"]
    assert report["overall"]["fail"] == 8
    assert report["overall"]["skipped"] == 2
    path = tmp_path / "result.json"
    write_report(path, report)
    assert read_json(path)[0] == report
    with pytest.raises(ValueError):
        aggregate([rows[0], {**rows[1], "mode": "offline_seeded"}])
