"""Controls for the integrated runner, metrics, manifest and regression gates."""

import json
import os
import sys

import pytest

from tests.evals import manifest as manifests
from tests.evals import perf, run_evals
from tests.evals.agent_scoring import disposition, metric_contract
from tests.evals.scoring import memory_metrics


def _case(case_id="C01", status="pass", failed=(), suite="agent"):
    return {"case_id": case_id, "status": status, "failure_kind": None, "mode": "offline_seeded",
            "family": "chat", "partition": "development", "evidence_mode": "controlled_provider",
            "failed": list(failed), "suite": suite}


def _run(dispositions, *, gold="a" * 64, mode="offline"):
    return {
        "run_id": "run-1", "mode": mode, "suites": ["agent"], "baseline_id": "base",
        "evaluator_version": "1.1.0", "metric_contract_version": {"agent": "1.1.0"},
        "identity": {"datasets": {"agent": {"id": "agent-workflow", "version": "1.0.0"}},
                     "gold": {"agent-labels-v1.json": gold}, "fixtures": {}, "corpus": None,
                     "provider": {}, "metric_contracts": {"agent": "1.1.0"},
                     "selection": {"agent": ["C01"]}, "mode": mode,
                     "evaluator": {"digest": "e" * 64},
                     "execution_contract": {"digest": "x" * 64}},
        "dispositions": dispositions, "metrics": {}, "known_findings": [],
    }


def test_empty_disposition_is_unverified():
    assert disposition([]) == "unverified"
    assert disposition([{"verdict": "pass"}]) == "pass"
    assert disposition([{"verdict": "pass"}, {"verdict": "fail"}]) == "fail"


def test_metric_contract_reports_a_b_c_d_and_coverage():
    contract = {"argument_predicates_applicable": 19, "operation_turns_applicable": 18,
                "operation_turns_without_predicates": 6, "business_answers_unverified": 2}
    metrics = {"required_arguments": [True] * 19, "conditional_arguments": [True] * 19,
               "exact_arguments": [True] * 12,
               "operation_contract": [True] * 15 + [False] * 3}
    result = metric_contract(contract, metrics)
    assert result["version"] == "1.1.0"
    assert result["argument_predicates"]["judged"] == 19
    assert result["conditional_predicates"]["applicable"] == 19
    assert result["argument_turns"] == {"applicable": 12, "judged": 12, "unverified": 0,
                                        "coverage": 1.0}
    assert result["operation_turns"]["judged"] == 18
    assert result["operation_turns_without_predicates"] == 6
    assert result["business_answers_unverified"] == 2
    assert result["superseded"]["exact_arguments"]["version"] == "1.0.0"


def test_memory_metrics_do_not_count_retrieval_miss_as_rewrite_recall():
    def recall(numerator):
        return {"numerator": numerator, "denominator": 1, "value": float(numerator),
                "applicable": True}

    rows = [{"topic_outcome": "corroborated", "metrics": {"rewrite_recall": recall(1)}},
            {"topic_outcome": "retrieval_miss", "metrics": {"rewrite_recall": recall(1)}},
            {"topic_outcome": "corroboration_rejected", "metrics": {"rewrite_recall": recall(1)}},
            {"topic_outcome": "absent_topic", "metrics": {"rewrite_recall": recall(0)}},
            {"case_id": "no-topic"}]
    result = memory_metrics(rows)
    assert result["applicable"] == 4
    assert result["rewrite_recall"] == {"numerator": 3, "denominator": 4, "value": 0.75,
                                        "applicable": True}
    assert result["topic_selection"]["numerator"] == 2
    assert result["retrieval_miss"]["numerator"] == 1
    assert result["corroboration_false_negative"]["numerator"] == 1
    assert result["corroboration_false_negative"]["denominator"] == 3


def test_perf_statistics_are_gated_by_population_size():
    small = perf.summary([1, 2, 3, 4], category="scenario")
    assert small["median"] == 2.5 and small["p95"] == 4 and small["p99"] is None
    assert small["values"] == [1.0, 2.0, 3.0, 4.0] and small["stable"] is False
    large = perf.summary(range(1, 101), category="scenario")
    assert large["p95"] == 95 and large["p99"] == 99 and large["values"] is None
    assert large["stable"] is True


def test_compatibility_allows_application_changes_but_not_gold_or_mode(tmp_path):
    baseline = _run({})
    candidate = _run({})
    assert manifests.compatibility(baseline, candidate) == []
    candidate["identity"]["gold"]["agent-labels-v1.json"] = "b" * 64
    assert "identity_mismatch:gold" in manifests.compatibility(baseline, candidate)
    candidate = _run({}, mode="live-full")
    assert "identity_mismatch:mode" in manifests.compatibility(baseline, candidate)
    candidate = _run({})
    candidate["identity"]["evaluator"]["digest"] = "z" * 64
    assert "evaluator_changed" in manifests.compatibility(baseline, candidate)


def test_compare_separates_regression_fix_and_coverage_loss():
    baseline = _run({"C01": _case(), "C02": _case("C02", "fail", ["x"]),
                     "C03": _case("C03", "pass")})
    candidate = _run({"C01": _case("C01", "fail", ["y"]),
                      "C02": _case("C02"), "C03": _case("C03", "unverified")})
    result = manifests.compare(baseline, candidate)
    assert result["status"] == "compatible"
    assert result["cases"]["regressed"] == ["C01"]
    assert result["cases"]["fixed"] == ["C02"]
    assert result["cases"]["coverage_regression"] == ["C03"]
    assert result["exit"] == 9


def test_compare_coverage_loss_is_not_an_improvement():
    baseline = _run({"C01": _case()})
    candidate = _run({"C01": _case("C01", "inconclusive")})
    result = manifests.compare(baseline, candidate)
    assert result["cases"]["coverage_regression"] == ["C01"]
    assert result["cases"]["fixed"] == []
    assert result["exit"] == 6


def test_incompatible_comparison_is_not_a_quality_verdict():
    baseline = _run({})
    candidate = _run({}, gold="b" * 64)
    result = manifests.compare(baseline, candidate)
    assert result["status"] == "incomparable"
    assert "identity_mismatch:gold" in result["reasons"]


def test_security_reconciliation_is_identity_based():
    expected = {"C01|gate-a|path-a|gate-a": "gate-a", "C01|gate-b|path-b|gate-b": "gate-b"}
    check = {"id": "gate-a", "evidence": "path-a", "gate": "gate-a", "verdict": "pass"}
    rows = [{"case_id": "C01", "assertions": [check]}, {"case_id": "C01", "assertions": [check]}]
    reconciliation = manifests.reconcile([], rows, {}, expected)
    assert reconciliation["expected"] == 2
    assert reconciliation["observed"] == 1
    assert reconciliation["duplicate"] == ["C01|gate-a|path-a|gate-a"]
    assert reconciliation["missing"] == ["C01|gate-b|path-b|gate-b"]
    assert reconciliation["historical_reported"]["assertions"] == 158
    assert len(reconciliation["gates"]) == 2


def test_baseline_is_compact_and_keeps_every_disposition(tmp_path):
    manifest = _run({"C01": _case(), "C02": _case("C02", "fail", ["x"])})
    manifest.update(evaluator_version="1.1.0", metric_contract_version={"agent": "1.1.0"},
                    repository={"commit": "c" * 40, "dirty": True, "source": {}},
                    artifacts={"agent": {"digest": "d" * 64}}, security={
                        "gate": "pass", "expected": 1, "observed": 1, "passed": 1,
                        "failed": 0, "gates": {"gate-a": {"expected": 1, "observed": 1}}},
                    semantic_review_queue=[], totals={"accounted": 2}, metrics={})
    baseline = manifests.baseline_from(manifest, baseline_id="offline-app-v1")
    assert baseline["dispositions"].keys() == {"C01", "C02"}
    assert [item["case_id"] for item in baseline["known_findings"]] == ["C02"]
    assert "summary" not in baseline and "transcript" not in json.dumps(baseline)
    assert baseline["generated_from"]["artifact_digest"]


def test_manifest_assembles_totals_and_rejects_unaccounted_selection(tmp_path):
    child = {"schema_version": 1, "complete": True, "security_gate": "pass",
             "dataset_id": "agent-workflow", "dataset_version": "1.0.0",
             "corpus_version": "v1", "models": {}, "digests": {"agent-labels-v1.json": "a" * 64},
             "metrics": {"tool_selection": {"value": 1.0}}, "performance": {},
             "cases": [_case()], "semantic_review_queue": [], "provider": {}}
    path = tmp_path / "agent.json"
    path.write_text(json.dumps(child), encoding="utf-8")
    manifest = manifests.assemble(suites=["agent"], mode="offline", selection={"agent": ["C01"]},
                                  excluded={}, children={"agent": path}, stack={},
                                  deadline_seconds=60, started_at=None,
                                  contract={"agent": "1.1.0"})
    assert manifest["totals"]["accounted"] == 1
    assert manifest["dispositions"]["C01"]["status"] == "pass"
    assert manifest["metrics"]["agent.tool_selection"]["value"] == 1.0
    assert manifest["identity"]["gold"]["agent-labels-v1.json"] == "a" * 64
    with pytest.raises(manifests.IntegrityError):
        manifests.assemble(suites=["agent"], mode="offline",
                           selection={"agent": ["C01", "C99"]},
                           excluded={}, children={"agent": path}, stack={},
                           deadline_seconds=60, started_at=None, contract={})


def test_source_identity_never_silently_truncates(monkeypatch):
    monkeypatch.setattr(manifests, "MAX_FILES", 0)
    with pytest.raises(manifests.IntegrityError, match="source_allowlist_exceeds_ceiling"):
        manifests.identity()


@pytest.mark.parametrize("argv", [
    ["validate"],
    ["list-cases", "--suite", "rag"],
    ["list-cases", "--suite", "agent"],
    ["list-cases", "--suite", "all"],
    ["run", "--suite", "all", "--mode", "offline", "--artifact-dir", "artifacts/run"],
    ["run", "--suite", "rag", "--mode", "scorer", "--artifact-dir", "artifacts/run"],
    ["run", "--suite", "agent", "--mode", "live-embeddings", "--artifact-dir", "artifacts/run"],
    ["run", "--suite", "all", "--mode", "live-full", "--artifact-dir", "artifacts/run"],
    ["report", "--source", "artifacts/run", "--out", "artifacts/report"],
    ["compare", "--baseline", "base.json", "--candidate", "run.json"],
    ["compare", "--baseline", "base.json", "--candidate", "run.json", "--report-only"],
    ["baseline", "--run", "run.json", "--id", "offline-app-v1", "--out", "base.json"],
])
def test_every_documented_command_parses(argv):
    assert run_evals.parser().parse_args(argv).command == argv[0]


@pytest.mark.parametrize("argv", [
    ["run", "--suite", "all", "--mode", "offline", "--artifact-dir", "x", "--unknown", "1"],
    ["run", "--suite", "phase16", "--mode", "offline", "--artifact-dir", "x"],
    ["compare", "--candidate", "run.json", "--strict-unknown"],
    [],
])
def test_unsupported_flags_exit_two(argv):
    assert run_evals.main(argv) == 2


def test_validate_and_list_cases_use_real_datasets(capsys):
    assert run_evals.main(["validate"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rag"]["cases"] == 48 and payload["agent"]["cases"] == 78
    assert run_evals.main(["list-cases", "--suite", "agent"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["agent"][0] == "A01" and "rag" not in listed


def test_compare_exit_codes_through_cli(tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    candidate = tmp_path / "candidate.json"
    baseline.write_text(json.dumps(_run({"C01": _case()})), encoding="utf-8")
    candidate.write_text(json.dumps(_run({"C01": _case("C01", "fail", ["x"])})), encoding="utf-8")
    assert run_evals.main(["compare", "--baseline", str(baseline),
                           "--candidate", str(candidate)]) == 9
    assert run_evals.main(["compare", "--baseline", str(baseline),
                           "--candidate", str(candidate), "--report-only"]) == 0
    candidate.write_text(json.dumps(_run({}, gold="b" * 64)), encoding="utf-8")
    assert run_evals.main(["compare", "--baseline", str(baseline),
                           "--candidate", str(candidate)]) == 6


def test_baseline_promotion_is_explicit_and_never_overwrites(tmp_path):
    run = tmp_path / "run.json"
    run.write_text(json.dumps(_run({})), encoding="utf-8")
    out = tmp_path / "baseline.json"
    assert run_evals.main(["baseline", "--run", str(run), "--id", "b1", "--out", str(out)]) == 0
    assert run_evals.main(["baseline", "--run", str(run), "--id", "b2", "--out", str(out)]) == 6


def test_live_mode_refuses_without_opt_in(tmp_path, monkeypatch):
    for name in ("PHASE15_LIVE", "PHASE15_QUOTA_CONFIRMED", "PHASE15_EVAL_GEMINI_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert run_evals.main(["run", "--suite", "all", "--mode", "live-full",
                           "--artifact-dir", str(tmp_path / "run")]) == 7


def test_intentional_control_failure_maps_to_eight(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("PHASE15_SMOKE_FAIL", "1")
    monkeypatch.setenv("TEST_STACK_ID", "stack")
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://local/test")
    monkeypatch.setenv("TEST_SUPABASE_SERVICE_ROLE_KEY", "local")
    monkeypatch.setattr(run_evals, "_execute", lambda *args, **kwargs: (1, "deliberate mismatch"))
    code = run_evals.run(SimpleNamespace(artifact_dir=str(tmp_path / "run"), mode="offline",
                                         suite="rag", deadline=1))
    assert code == 8


def test_cleanup_and_offline_transport_are_blocking_integrity_problems():
    manifest = _run({})
    manifest.update(security={"missing": []}, totals={"accounted": 1, "selected": 1},
                    mode="offline", artifacts={})
    manifests.integrity(manifest, cleanup_ok=False, transport_attempts=1)
    assert manifest["integrity"]["status"] == "fail"
    assert "cleanup_unverified" in manifest["integrity"]["problems"]
    assert "unauthorized_live_transport" in manifest["integrity"]["problems"]


def test_child_execution_is_bounded_and_killed_at_the_deadline():
    code, output = run_evals._execute(
        [sys.executable, "-B", "-c", "import time; time.sleep(30)"], dict(os.environ), 1)
    assert code == 4 and "timeout" in output


def test_interruption_records_partial_execution(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("TEST_STACK_ID", "stack")
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://local/test")
    monkeypatch.setenv("TEST_SUPABASE_SERVICE_ROLE_KEY", "local")
    monkeypatch.delenv("PHASE15_SMOKE_FAIL", raising=False)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(run_evals, "_execute", interrupted)
    directory = tmp_path / "run"
    assert run_evals.run(SimpleNamespace(artifact_dir=str(directory), mode="offline",
                                         suite="all", deadline=1)) == 4
    execution = json.loads((directory / "execution.json").read_text(encoding="utf-8"))
    assert execution["interrupted"] is True and execution["status"] == "stopped"
    assert execution["exit"] == 4 and execution["suites"] == {}
    assert (directory / "stack.json").exists()
