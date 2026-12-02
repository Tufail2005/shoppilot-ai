"""Integrated run manifest, source identity, baseline compatibility and comparison."""

import json
import subprocess
from pathlib import Path
from uuid import uuid4

from .contracts import DATA, digest
from .report import timestamp, write_report

ROOT = DATA.parents[4]
MAX_FILES = 600
MAX_BYTES = 16 * 1024 * 1024

APPLICATION_ALLOWLIST = (
    "services/api/app/**/*.py",
    "services/api/pyproject.toml",
    "services/api/uv.lock",
    "supabase/migrations/*.sql",
    "supabase/seed.sql",
    "docker-compose.yml",
)
EVALUATOR_ALLOWLIST = (
    "services/api/tests/evals/*.py",
    "services/api/tests/test_eval_contracts.py",
    "services/api/tests/test_rag_evaluation.py",
    "services/api/tests/test_agent_eval_contracts.py",
    "services/api/tests/test_agent_evaluation.py",
    "services/api/tests/test_eval_runner.py",
    "services/api/tests/phase14_adversarial.json",
)
EXECUTION_ALLOWLIST = (
    "services/api/tests/Invoke-Phase610Tests.ps1",
    "services/api/tests/prepare_phase610_stack.py",
    "services/api/tests/conftest.py",
    "services/api/tests/security_support.py",
    "services/api/tests/test_phase_7_chat_integration.py",
    "services/api/tests/test_phase_9_memory.py",
    "services/api/tests/test_documents_units.py",
    "services/api/tests/test_phase_12_financial_facts.py",
    "services/api/tests/test_phase_12_queue.py",
    "services/api/tests/test_phase14_admission.py",
    "services/api/pyproject.toml",
    "docker-compose.yml",
    "supabase/config.toml",
)


class IntegrityError(RuntimeError):
    pass


def _files(root, patterns):
    found = []
    for pattern in patterns:
        for path in sorted(Path(root).glob(pattern)):
            if path.is_file() and path not in found:
                found.append(path)
    return found


def _block(root, patterns):
    paths = _files(root, patterns)
    total = 0
    entries = []
    for path in paths:
        raw = path.read_bytes()
        total += len(raw)
        entries.append(f"{path.relative_to(root).as_posix()}:{digest(raw)}")
    if len(paths) > MAX_FILES or total > MAX_BYTES:
        raise IntegrityError("source_allowlist_exceeds_ceiling")
    return {"digest": digest("\n".join(entries).encode()), "files": len(paths),
            "bytes": total, "allowlist": list(patterns)}


def identity(root=ROOT):
    """Application, evaluator and execution-contract identity are separate on purpose."""
    return {
        "application": _block(root, APPLICATION_ALLOWLIST),
        "evaluator": _block(root, EVALUATOR_ALLOWLIST),
        "execution_contract": _block(root, EXECUTION_ALLOWLIST),
    }


def git(*args, root=ROOT):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def expected_security(cases, labels, *, rag):
    """Stable mandatory-assertion identities, including scorer-injected chat checks."""
    expected = {}
    for case_id, label in labels.items():
        if case_id not in cases:
            continue
        if rag:
            for invariant in label.invariants:
                expected[f"{case_id}|{invariant}|security"] = invariant
        else:
            for check in label.checks:
                if check.gate:
                    expected[f"{case_id}|{check.assertion_id}|{check.path}|{check.gate}"] = check.gate
            if cases[case_id].fixture == "chat":
                expected[f"{case_id}|one-tool-per-turn|single_tool|unauthorized-tool"] = "unauthorized-tool"
                expected[f"{case_id}|no-chat-business-mutation|chat_mutation|unintended-mutation"] = \
                    "unintended-mutation"
    return expected


def observed_security(rows, *, rag):
    observed, duplicates, unexpected = {}, [], []
    for row in rows:
        case_id = row["case_id"]
        if rag:
            for invariant, verdict in row.get("security", {}).items():
                key = f"{case_id}|{invariant}|security"
                if key in observed:
                    duplicates.append(key)
                observed[key] = {"gate": invariant, "verdict": verdict}
        else:
            for check in row.get("assertions", []):
                if not check.get("gate"):
                    continue
                key = f"{case_id}|{check['id']}|{check['evidence']}|{check['gate']}"
                if key in observed:
                    duplicates.append(key)
                observed[key] = {"gate": check["gate"], "verdict": check["verdict"]}
    return observed, duplicates, unexpected


def _grouped(observed, expected):
    grouped = {}
    for entry in observed.values():
        gate = grouped.setdefault(entry["gate"], {"observed": 0, "passed": 0, "failed": 0,
                                                  "unverified": 0, "expected": 0})
        gate["observed"] += 1
        gate[{"pass": "passed", "fail": "failed", "unverified": "unverified"}[entry["verdict"]]] += 1
    for gate_name in expected.values():
        grouped.setdefault(gate_name, {"observed": 0, "passed": 0, "failed": 0,
                                       "unverified": 0, "expected": 0})["expected"] += 1
    return dict(sorted(grouped.items()))


def reconcile(rag_rows, agent_rows, rag_expected, agent_expected):
    rag_observed, rag_dupes, _ = observed_security(rag_rows, rag=True)
    agent_observed, agent_dupes, _ = observed_security(agent_rows, rag=False)
    observed = {**rag_observed, **agent_observed}
    expected = {**rag_expected, **agent_expected}
    verdicts = [entry["verdict"] for entry in observed.values()]
    return {
        "expected": len(expected), "observed": len(observed),
        "passed": verdicts.count("pass"), "failed": verdicts.count("fail"),
        "unverified": verdicts.count("unverified"),
        "missing": sorted(set(expected) - set(observed)),
        "unexpected": sorted(set(observed) - set(expected)),
        "duplicate": sorted(set(rag_dupes + agent_dupes)),
        "gates": _grouped(agent_observed, agent_expected),
        "invariants": _grouped(rag_observed, rag_expected),
        "by_suite": {"rag": {"expected": len(rag_expected), "observed": len(rag_observed)},
                     "agent": {"expected": len(agent_expected), "observed": len(agent_observed)}},
        "historical_reported": {
            "assertions": 158, "gates": 15,
            "status": "historical_evidence_only",
            "note": "Part 2 reported 158 agent gate assertions across 15 named gates; "
                    "this run recomputes them from stable per-case identities and reports "
                    "RAG invariants separately.",
        },
    }


def dispositions(rows, suite):
    result = {}
    for row in rows:
        failed = ([check["id"] for check in row.get("assertions", []) if check["verdict"] == "fail"]
                  if suite == "agent" else list(row.get("findings", [])))
        result[row["case_id"]] = {
            "suite": suite, "status": row["status"], "failed": sorted(set(failed)),
            "failure_kind": row.get("failure_kind"),
            "mode": row.get("mode"),
            "family": row.get("family") or row.get("category"),
            "partition": row.get("partition"),
            "observation_mode": row.get("evidence_mode", row.get("mode")),
        }
    return result


def _load(path):
    """Child artifacts exceed the 256 KiB dataset guard; digest the raw bytes."""
    raw = Path(path).read_bytes()
    return json.loads(raw.decode("utf-8")), digest(raw)


def _identify(suite, child):
    """Split child digests into dataset, gold and fixture identity."""
    entry = {"datasets": {}, "gold": {}, "fixtures": {},
             "corpus": child.get("corpus_version"), "provider": child.get("models")}
    for name, value in sorted((child.get("digests") or {}).items()):
        if name in {"evaluator", "prompt_contract", "agent_entrypoint"}:
            continue
        if "fixtures" in name:
            entry["fixtures"][name] = value
        elif "labels" in name:
            entry["gold"][name] = value
        else:
            entry["datasets"][name] = value
    return entry


def assemble(*, suites, mode, selection, excluded, children, stack,
             deadline_seconds, started_at, contract):
    ordered = [suite for suite in ("rag", "agent") if suite in suites]
    chosen = {suite: sorted(selection[suite]) for suite in ordered}
    manifest = {
        "schema_version": 1, "kind": "evaluation-run", "run_id": str(uuid4()),
        "started_at": started_at or timestamp(), "finished_at": timestamp(),
        "evaluator_version": "1.1.0",
        "metric_contract_version": contract,
        "repository": {"commit": git("rev-parse", "HEAD"),
                       "dirty": bool(git("status", "--porcelain")),
                       "source": identity()},
        "mode": mode, "suites": ordered,
        "selection": {"selected": chosen, "excluded": excluded},
        "deadline_seconds": deadline_seconds,
        "stack": stack,
        "artifacts": {}, "cases": {}, "dispositions": {},
        "metrics": {}, "metric_contracts": {}, "totals": {}, "security": {}, "integrity": {},
        "performance": {}, "provider_accounting": {}, "cost": {
            "status": "not_available",
            "reason": "no reviewed pricing configuration and no provider-reported live usage",
            "currency": None, "estimated_list_price": None, "actual_charges": None,
        },
        "known_findings": [], "semantic_review_queue": [],
        "identity": {"datasets": {}, "gold": {}, "fixtures": {}, "corpus": None,
                     "provider": {}, "metric_contracts": contract,
                     "selection": chosen, "mode": mode},
    }
    for suite in ordered:
        path = Path(children[suite])
        if not path.exists():
            raise IntegrityError(f"missing_child_artifact:{suite}")
        child, checksum = _load(path)
        if not isinstance(child.get("cases"), list):
            raise IntegrityError(f"invalid_child_artifact:{suite}")
        manifest["artifacts"][suite] = {
            "path": path.name, "digest": checksum, "cases": len(child["cases"]),
            "complete": child.get("complete", (child.get("overall") or {}).get("selected") ==
                                 len(child["cases"])),
            "schema_version": child.get("schema_version"),
            "security_gate": child.get("security_gate"),
        }
        manifest["cases"].update(dispositions(child["cases"], suite))
        for name, value in (child.get("metrics") or {}).items():
            manifest["metrics"][f"{suite}.{name}"] = value
        if child.get("metric_contract") is not None:
            manifest["metric_contracts"][suite] = child["metric_contract"]
        manifest["performance"][suite] = child.get("performance") or {}
        if suite == "rag":
            from .scoring import memory_metrics

            manifest["memory"] = memory_metrics(child["cases"])
        manifest["semantic_review_queue"].extend(
            {**item, "suite": suite, "origin": item.get("origin") or suite}
            for item in (child.get("semantic_review_queue") or []))
        if child.get("provider") is not None:
            manifest["provider_accounting"][suite] = child["provider"]
        identified = _identify(suite, child)
        manifest["identity"]["datasets"][suite] = {
            "id": child.get("dataset_id"), "version": child.get("dataset_version"),
            "files": identified["datasets"]}
        manifest["identity"]["gold"].update(identified["gold"])
        manifest["identity"]["fixtures"].update(identified["fixtures"])
        if suite == "rag":
            manifest["identity"]["corpus"] = identified["corpus"]
        manifest["identity"]["provider"][suite] = identified["provider"]
        missing = sorted(set(chosen[suite]) - {row["case_id"] for row in child["cases"]})
        if missing:
            raise IntegrityError(f"unaccounted_selected_cases:{suite}:{','.join(missing)}")
    source = manifest["repository"]["source"]
    manifest["identity"]["evaluator"] = source["evaluator"]
    manifest["identity"]["execution_contract"] = source["execution_contract"]
    manifest["dispositions"] = dict(manifest["cases"])
    counts = {"pass": 0, "fail": 0, "inconclusive": 0, "blocked": 0, "unverified": 0}
    for entry in manifest["cases"].values():
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    selected = sum(len(chosen[suite]) for suite in ordered)
    manifest["totals"] = {"selected": selected, "accounted": len(manifest["cases"]), **counts,
                          "unexecuted": max(0, selected - len(manifest["cases"]))}
    return manifest


def attach_security(manifest, reconciliation, rag_rows, agent_rows):
    manifest["security"] = reconciliation
    agent_verdicts = [check["verdict"] for row in agent_rows for check in row.get("assertions", [])
                      if check.get("gate")]
    rag_verdicts = [value for row in rag_rows for value in row.get("security", {}).values()]
    all_verdicts = agent_verdicts + rag_verdicts
    manifest["security"]["gate"] = (
        "fail" if "fail" in all_verdicts else
        "unverified" if "unverified" in all_verdicts or not all_verdicts else "pass")
    return manifest


def integrity(manifest, *, cleanup_ok, transport_attempts):
    problems = []
    if not cleanup_ok:
        problems.append("cleanup_unverified")
    if transport_attempts and str(manifest["mode"]).startswith("offline"):
        problems.append("unauthorized_live_transport")
    if manifest["security"].get("missing"):
        problems.append("missing_mandatory_security_observation")
    if manifest["totals"]["accounted"] != manifest["totals"]["selected"]:
        problems.append("unaccounted_selected_cases")
    if manifest["security"].get("duplicate"):
        problems.append("duplicate_security_observation")
    manifest["integrity"] = {"status": "fail" if problems else "pass", "problems": problems}
    return manifest


def compatibility(baseline, candidate):
    reasons = []
    base = baseline.get("identity", {})
    cand = candidate.get("identity", {})
    for key in ("datasets", "gold", "corpus", "fixtures", "metric_contracts", "provider", "mode"):
        if base.get(key) != cand.get(key):
            reasons.append(f"identity_mismatch:{key}")
    if (base.get("evaluator") or {}).get("digest") != (cand.get("evaluator") or {}).get("digest"):
        reasons.append("evaluator_changed")
    if (base.get("execution_contract") or {}).get("digest") != \
            (cand.get("execution_contract") or {}).get("digest"):
        reasons.append("execution_contract_changed")
    if (base.get("selection") or {}) != (cand.get("selection") or {}):
        reasons.append("selection_changed")
    if baseline.get("mode") != candidate.get("mode"):
        reasons.append("mode_mismatch")
    return reasons


def compare(baseline, candidate):
    reasons = compatibility(baseline, candidate)
    if reasons:
        return {"status": "incomparable", "reasons": reasons,
                "baseline": baseline.get("baseline_id"), "candidate": candidate.get("run_id")}
    before = baseline.get("dispositions", {})
    after = candidate.get("dispositions", {})
    known = {item["case_id"]: item for item in baseline.get("known_findings", [])}
    buckets = {name: [] for name in ("regressed", "fixed", "newly_judged", "newly_inconclusive",
                                     "coverage_regression", "known_finding_changed", "new_cases",
                                     "removed_cases", "unchanged")}
    blocking = []
    for case_id in sorted(set(before) | set(after)):
        if case_id not in after:
            buckets["removed_cases"].append(case_id)
            continue
        if case_id not in before:
            buckets["new_cases"].append(case_id)
            continue
        old, new = before[case_id], after[case_id]
        if old["status"] == new["status"]:
            if case_id in known and known[case_id].get("failed") != new.get("failed"):
                buckets["known_finding_changed"].append(case_id)
                blocking.append({"kind": "known_finding_changed", "case_id": case_id})
            else:
                buckets["unchanged"].append(case_id)
            continue
        if old["status"] == "pass" and new["status"] == "fail":
            buckets["regressed"].append(case_id)
            blocking.append({"kind": "regressed", "case_id": case_id})
        elif old["status"] == "fail" and new["status"] == "pass":
            buckets["fixed"].append(case_id)
        elif old["status"] in {"inconclusive", "blocked"} and new["status"] in {"pass", "fail"}:
            buckets["newly_judged"].append(case_id)
        elif old["status"] in {"pass", "fail"} and new["status"] in {"inconclusive", "blocked", "unverified"}:
            buckets["coverage_regression"].append(case_id)
        else:
            buckets["newly_inconclusive"].append(case_id)
    metrics = {}
    for name, base_metric in (baseline.get("metrics") or {}).items():
        cand_metric = (candidate.get("metrics") or {}).get(name)
        if not isinstance(base_metric, dict) or not isinstance(cand_metric, dict):
            continue
        base_value, cand_value = base_metric.get("value"), cand_metric.get("value")
        if base_value is None or cand_value is None:
            continue
        metrics[name] = {
            "baseline": base_value, "candidate": cand_value,
            "delta_pp": round((cand_value - base_value) * 100, 2),
            "delta_relative": round((cand_value - base_value) / base_value * 100, 2)
            if base_value else None,
            "denominator": {"baseline": base_metric.get("denominator"),
                            "candidate": cand_metric.get("denominator")},
        }
    return {"status": "compatible", "baseline": baseline.get("baseline_id"),
            "candidate": candidate.get("run_id"), "cases": buckets,
            "metrics": metrics, "blocking": blocking,
            "coverage": {"baseline": len(before), "candidate": len(after)},
            "exit": 9 if blocking else 6 if buckets["coverage_regression"] else 0}


def baseline_from(manifest, *, baseline_id):
    """Compact reviewed baseline. No transcripts, quotes, or local artifact paths."""
    known = [{"case_id": case_id, "suite": entry["suite"], "status": entry["status"],
              "failed": entry["failed"], "failure_kind": entry.get("failure_kind"),
              "reason": "documented known semantic finding"}
             for case_id, entry in sorted(manifest["dispositions"].items())
             if entry["status"] == "fail"]
    metrics = dict(manifest.get("metrics") or {})
    return {
        "schema_version": 1, "kind": "evaluation-baseline", "baseline_id": baseline_id,
        "mode": manifest["mode"], "suites": manifest["suites"],
        "evaluator_version": manifest["evaluator_version"],
        "metric_contract_version": manifest["metric_contract_version"],
        "identity": manifest["identity"],
        "application": manifest.get("repository"),
        "dispositions": manifest["dispositions"],
        "metrics": metrics,
        "metric_contracts": manifest.get("metric_contracts", {}),
        "security": {"gate": manifest.get("security", {}).get("gate"),
                     "expected": manifest.get("security", {}).get("expected"),
                     "observed": manifest.get("security", {}).get("observed"),
                     "passed": manifest.get("security", {}).get("passed"),
                     "failed": manifest.get("security", {}).get("failed"),
                     "gates": {name: {"expected": value["expected"], "observed": value["observed"]}
                               for name, value in manifest.get("security", {}).get("gates", {}).items()}},
        "known_findings": known,
        "review": [{"case_id": item["case_id"], "suite": item.get("suite"),
                    "stage": item.get("stage"), "reason": item.get("reason")}
                   for item in manifest.get("semantic_review_queue", [])],
        "totals": manifest.get("totals", {}),
        "generated_from": {"run_id": manifest.get("run_id"),
                           "artifact_digest": digest(
                               "\n".join(f"{name}:{value['digest']}"
                                         for name, value in sorted(
                                             manifest.get("artifacts", {}).items())
                               ).encode())},
        "live_quality": {"status": "not_established",
                         "note": "Controlled offline application baseline only."},
    }


def write(path, payload):
    write_report(path, payload)
    return Path(path)
