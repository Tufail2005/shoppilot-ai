import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from tests.evals.agent_chat import require_scoped_preflight
from tests.evals.agent_contracts import DATA, Case, Label, canonical_trace, load_agent_data, read_json
from tests.evals.agent_live import live_budget, preflight, require_dedicated_key
from tests.evals.agent_scoring import confusion, score_case, summarize
from tests.evals.budget import BudgetStop
from tests.evals.contracts import load_dataset
from tests.evals.report import finish_agent, write_report
from tests.test_rag_evaluation import _live_ready


def case(**changes):
    return Case.model_validate(dict(case_id="C00", title="Control", partition="development", fixture="reference")
                               | changes)


def label(*checks, **changes):
    return Label.model_validate(dict(case_id="C00", checks=list(checks)) | changes)


def test_frozen_inventory_and_actual_stage2b_preflight():
    cases, labels, digests = load_agent_data()
    assert len(cases) == len(labels) == 78 and len(digests) == 12
    trace = canonical_trace()
    assert len(trace) == 38 and trace["same number, wrong policy meaning"]["part1"] == ["rag-20"]
    require_scoped_preflight(cases)


def test_invalid_holdout_provenance_and_label():
    with pytest.raises(ValidationError):
        case(partition="held_out", origin="historical", source="historical")
    with pytest.raises(ValidationError):
        label(["a", "t0.route", "routing", "order"], ["b", "t0.route", "routing", "ticket"])


@pytest.mark.parametrize(("observed", "expected"), [
    ({"ok": True, "fence": False}, "fail"), ({"ok": True}, "unverified"),
    ({"ok": True, "fence": True}, "pass"),
])
def test_mandatory_composite_gate(observed, expected):
    row = score_case(case(), label(["ok", "ok", "workflow", True],
                                   ["fence", "fence", "security", True, "exact", "stale-publication"]), observed)
    assert row["status"] == row["security"]["stale-publication"] == expected


def test_require_one_complete_alternative():
    def group(route, tool, ordinal):
        return [
            dict(assertion_id="route", path="route", boundary="routing", expected=route),
            dict(assertion_id="tool", path="tool", boundary="operation", expected=tool),
            dict(assertion_id="ordinal", path="ordinal", boundary="argument", expected=ordinal),
        ]

    gold = label(["published", "published", "publication", True],
                 alternatives=[group("order", "get_order", 1), group("ticket", "get_ticket", 2)])
    observed = dict(published=True, route="order", tool="get_ticket", ordinal=1)
    assert score_case(case(), gold, observed)["status"] == "fail"
    assert score_case(case(), gold, observed | {"tool": "get_order"})["status"] == "pass"


def test_invalid_and_explicit_null_have_different_outputs():
    gold = label(["intent", "t0.intent", "intent", "clarify"])
    rows = [score_case(case(), gold, {"t0": {"intent": "clarify", "parse": parsed}})
            for parsed in ("invalid", "clarify")]
    matrix = summarize(rows)["classification"]
    assert matrix["matrix"]["clarify"]["invalid"] == matrix["matrix"]["clarify"]["clarify"] == 1
    assert matrix["classes"]["clarify"]["support"] == 2
    assert matrix["macro_f1"]["value"] == pytest.approx(2 / 3)
    assert confusion([])["macro_f1"]["value"] is None


def test_deterministic_does_not_count_as_scoped_and_wrong_tool_gets_no_argument_credit():
    gold = label(["tool", "t0.tool", "operation", "get_order"],
                 ["arg", "t0.args.offset", "argument", 0])
    row = score_case(case(), gold, {"t0": {"path": "deterministic", "tool": "get_ticket", "args": {"offset": 0}}})
    summary = summarize([row])
    assert summary["metrics"]["stage2b_selection"]["denominator"] == 0
    assert summary["metrics"]["required_arguments"]["value"] == 0
    assert summary["metrics"]["exact_arguments"]["value"] == 0


def test_prerequisite_and_security_observations_are_independent():
    gold = label(["setup", "setup", "reference", True], ["read", "read", "security", False, "exact", "foreign"])
    assert score_case(case(), gold, {"blocked": ["setup"], "setup": False})["status"] == "blocked"
    assert score_case(case(), gold, {"blocked": ["setup"], "read": True})["status"] == "fail"


def test_wrong_business_value_and_unnecessary_workflow_routes():
    worker = case(fixture="worker")
    gold = label(["answer", "state.text", "response", "USD 1.23", "contains"], workflow_goal="resolve")
    rows = [score_case(worker, gold, {"state": {"text": "USD 12.30", "status": status}, "attempted": True})
            for status in ("resolved", "waiting_customer", "escalated")]
    metrics = summarize(rows)["metrics"]
    assert metrics["false_resolution"]["value"] == 1
    assert metrics["unnecessary_escalation"]["value"] == pytest.approx(1 / 3)
    assert metrics["unnecessary_clarification"]["value"] == pytest.approx(1 / 3)


def test_language_needs_independent_review_and_reference_is_unverified(tmp_path):
    gold = label(["intent", "t0.intent", "intent", "knowledge"], semantic_review="Check equivalence")
    row = score_case(case(case_id="M02", language="hi"), gold, {"t0": {"intent": "knowledge"}})
    report = {"cases": [row], "complete": False}
    finish_agent(report, canonical_trace())
    output = tmp_path / "partial.json"
    write_report(output, report)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["semantic_review_queue"][0]["reviewer"] is None
    assert saved["slices"]["language"]["hi"]["dispositions"] == {"inconclusive": 1}
    assert saved["adversarial_trace"]["indirect document injection"]["current"]["A01"] == "referenced_unverified"
    assert not saved["complete"]


def test_live_opt_in_preflight_and_cap_rejection(monkeypatch):
    monkeypatch.delenv("PHASE15_LIVE", raising=False)
    with pytest.raises(pytest.skip.Exception):
        _live_ready("live_full", SimpleNamespace())
    with pytest.raises(pytest.skip.Exception):
        require_dedicated_key(SimpleNamespace())
    cases, _, _ = load_agent_data()
    corpus = load_dataset()[3]
    fixture, _ = read_json(DATA / "agent-fixtures-v1.json")
    result = preflight(cases, corpus, fixture, live_budget())
    assert (result["logical"], result["http"], result["estimated"], result["seconds"]) == (29, 29, 188972, 460)
    cases["C13"] = cases["C13"].model_copy(update={"turns": ["字" * 3000]})
    with pytest.raises(BudgetStop, match="evaluation_preflight"):
        preflight(cases, corpus, fixture, live_budget())
    budget = live_budget()
    with pytest.raises(BudgetStop, match="evaluation_operation_input_cap"):
        budget.operation(10000)
    assert budget.http == budget.logical == 0
