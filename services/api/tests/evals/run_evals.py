"""One evaluation entrypoint: validate, list, run, report, compare, baseline.

The PowerShell runner owns the disposable stack. This module owns dataset
validation, bounded child execution, manifest assembly and exit codes.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import manifest as manifests
from .agent_contracts import LIVE_IDS as AGENT_LIVE_IDS
from .agent_contracts import canonical_trace, load_agent_data
from .budget import LIVE_IDS as RAG_LIVE_IDS
from .budget import MAX_ESTIMATED, MAX_HTTP, MAX_LOGICAL
from .contracts import load_dataset
from .report import timestamp, write_report

API = Path(__file__).resolve().parents[2]
BASELINE = API / "tests" / "evals" / "baselines" / "offline-app-v1.json"
SUITES = ("rag", "agent")
MODES = {"scorer": None, "offline": "offline_seeded",
         "live-embeddings": "live_embeddings", "live-full": "live_full"}
EXIT = {"ok": 0, "internal": 1, "args": 2, "dataset": 3, "execution": 4,
        "security": 5, "integrity": 6, "live": 7, "control": 8, "regression": 9}
SECRET = re.compile(r"AIza[0-9A-Za-z_-]{35}|postgres(?:ql)?://\S+")


class RunnerError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _read(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _datasets():
    try:
        inputs, cases, gold, corpus, _, digests = load_dataset()
        agent_cases, agent_gold, agent_digests = load_agent_data()
        canonical_trace()
    except ValueError as exc:
        raise RunnerError(EXIT["dataset"], f"dataset invalid: {exc}") from exc
    return {"rag": (cases, gold, digests), "agent": (agent_cases, agent_gold, agent_digests)}


def validate():
    data = _datasets()
    return {suite: {"cases": len(data[suite][0]), "gold": len(data[suite][1])}
            for suite in SUITES}


def list_cases(suite):
    data = _datasets()
    return {name: sorted(data[name][0]) for name in SUITES if suite in (name, "all")}


def _stack(directory):
    stack = _read(Path(directory) / "stack.json")
    if stack is not None:
        return stack
    return {"id": os.environ.get("TEST_STACK_ID"), "cleanup": "pending_owned_stack_teardown",
            "started_at": timestamp(), "source": "environment"}


def _execution(directory):
    return _read(Path(directory) / "execution.json",
                 {"status": "not_recorded", "suites": {}, "exit": EXIT["execution"]})


def _cleanup(directory):
    return _read(Path(directory) / "cleanup.json",
                 {"status": "pending_owned_stack_teardown",
                  "reason": "the owning stack runner has not reported teardown"})


def _redact(text):
    return SECRET.sub("[redacted]", text)


def _execute(command, environment, timeout):
    process = subprocess.Popen(command, cwd=API, env=environment, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        output, _ = process.communicate(timeout=timeout)
        return process.returncode, output
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate()
        return EXIT["execution"], (output or "") + "\ntimeout: evaluation deadline exceeded"
    except BaseException:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
        raise


def _live_ready(mode):
    if mode == "scorer" or mode == "offline":
        return
    missing = [name for name in ("PHASE15_LIVE", "PHASE15_QUOTA_CONFIRMED", "PHASE15_EVAL_GEMINI_KEY")
               if not os.environ.get(name)]
    if missing or os.environ.get("PHASE15_LIVE") != "1" or os.environ.get("PHASE15_QUOTA_CONFIRMED") != "1":
        raise RunnerError(EXIT["live"],
                          "live evaluation requires explicit opt-in, confirmed quota and a dedicated key")


def _suite_command(suite):
    return [sys.executable, "-B", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
            "--tb=short", f"tests/test_{suite}_evaluation.py"]


def run(args):
    directory = Path(args.artifact_dir).resolve()
    if (directory / "run.json").exists():
        raise RunnerError(EXIT["integrity"], "run.json already exists; choose a new artifact directory")
    if args.mode == "live-embeddings" and args.suite in ("agent", "all"):
        raise RunnerError(EXIT["args"], "live-embeddings applies to the rag suite only")
    _live_ready(args.mode)
    if args.mode == "scorer":
        return _run_scorer(directory, args.deadline)
    missing = [name for name in ("TEST_STACK_ID", "TEST_DATABASE_URL", "TEST_SUPABASE_SERVICE_ROLE_KEY")
               if not os.environ.get(name)]
    if missing:
        raise RunnerError(EXIT["execution"],
                          "run requires the disposable stack environment: " + ", ".join(missing))
    directory.mkdir(parents=True, exist_ok=True)
    if not (directory / "stack.json").exists():
        write_report(directory / "stack.json", _stack(directory))
    selected = [name for name in SUITES if args.suite in (name, "all")]
    execution = {"started_at": timestamp(), "mode": args.mode, "deadline": args.deadline,
                 "suites": {}, "interrupted": False, "status": "running"}
    code = EXIT["ok"]
    try:
        for suite in selected:
            child = directory / f"{suite}.json"
            environment = {**os.environ,
                           "PHASE15_EVAL_MODE": MODES[args.mode],
                           "PHASE15_EVAL_ARTIFACT": str(child),
                           "PYTHONDONTWRITEBYTECODE": "1"}
            result, output = _execute(_suite_command(suite), environment, args.deadline)
            (directory / f"{suite}.log").write_text(_redact(output), encoding="utf-8")
            execution["suites"][suite] = {"exit": result, "artifact": child.name,
                                          "artifact_written": child.exists()}
            if result != 0:
                code = EXIT["control"] if os.environ.get("PHASE15_SMOKE_FAIL") == "1" else \
                    _classify_child(child, result)
                break
    except KeyboardInterrupt:
        execution["interrupted"] = True
        code = EXIT["execution"]
    finally:
        execution["exit"] = code
        execution["status"] = "complete" if code == EXIT["ok"] else "stopped"
        execution["finished_at"] = timestamp()
        write_report(directory / "execution.json", execution)
    return code


def _classify_child(child, result):
    report = _read(child)
    if report is None:
        return EXIT["execution"]
    if report.get("security_gate") == "fail":
        return EXIT["security"]
    if result in (2, 3):
        return EXIT["dataset"]
    return EXIT["execution"]


def _run_scorer(directory, deadline):
    directory.mkdir(parents=True, exist_ok=True)
    validate()
    command = [sys.executable, "-B", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
               "--tb=short", "tests/test_eval_contracts.py",
               "tests/test_agent_eval_contracts.py", "tests/test_eval_runner.py"]
    result, output = _execute(command, {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, deadline)
    (directory / "scorer.log").write_text(_redact(output), encoding="utf-8")
    write_report(directory / "scorer.json", {"kind": "scorer-controls", "exit": result,
                                             "finished_at": timestamp()})
    return EXIT["ok"] if result == 0 else EXIT["integrity"]


def _reconcile(directory, data):
    rag_rows = (_read(directory / "rag.json") or {}).get("cases", [])
    agent_rows = (_read(directory / "agent.json") or {}).get("cases", [])
    rag_cases, rag_gold, _ = data["rag"]
    agent_cases, agent_gold, _ = data["agent"]
    expected_rag = manifests.expected_security(rag_cases, rag_gold, rag=True)
    expected_agent = manifests.expected_security(agent_cases, agent_gold, rag=False)
    return manifests.reconcile(rag_rows, agent_rows, expected_rag, expected_agent), \
        rag_rows, agent_rows


def _manifest(directory, data):
    execution = _execution(directory)
    cleanup = _cleanup(directory)
    suites = [suite for suite in SUITES if (directory / f"{suite}.json").exists()]
    if not suites:
        raise RunnerError(EXIT["execution"], "no child suite artifact to report")
    child_mode = ((_read(directory / "rag.json") or {}).get("mode")
                  or (_read(directory / "agent.json") or {}).get("mode"))
    mode = execution.get("mode") or child_mode or "offline"
    offline = str(mode).startswith("offline")
    selection = {suite: sorted(data[suite][0]) if offline
                 else sorted(RAG_LIVE_IDS if suite == "rag" else AGENT_LIVE_IDS)
                 for suite in suites}
    manifest = manifests.assemble(
        suites=suites, mode=mode, selection=selection,
        excluded={suite: sorted(set(data[suite][0]) - set(selection[suite])) for suite in suites},
        children={suite: directory / f"{suite}.json" for suite in suites},
        stack=_stack(directory), deadline_seconds=execution.get("deadline"),
        started_at=execution.get("started_at"), contract=_contracts(data))
    reconciliation, rag_rows, agent_rows = _reconcile(directory, data)
    manifests.attach_security(manifest, reconciliation, rag_rows, agent_rows)
    aggregate = {
        "logical_operations": sum((value or {}).get("logical_operations") or 0
                                  for value in manifest["provider_accounting"].values()),
        "http_attempts": sum((value or {}).get("http_attempts") or 0
                             for value in manifest["provider_accounting"].values()),
        "admission_estimated_input_charge": sum(
            (value or {}).get("admission_estimated_input_charge") or 0
            for value in manifest["provider_accounting"].values()),
    }
    aggregate["limits"] = {"logical_operations": MAX_LOGICAL, "http_attempts": MAX_HTTP,
                           "admission_estimated_input_charge": MAX_ESTIMATED}
    aggregate["exceeded"] = any(aggregate[name] > aggregate["limits"][name] for name in
                                ("logical_operations", "http_attempts",
                                 "admission_estimated_input_charge"))
    manifest["provider_accounting"]["aggregate"] = aggregate
    manifests.integrity(manifest, cleanup_ok=True, transport_attempts=aggregate["http_attempts"])
    if cleanup.get("status") != "pass":
        manifest["integrity"]["problems"].append("cleanup_unverified")
        manifest["integrity"]["status"] = "fail"
    if aggregate["exceeded"]:
        manifest["integrity"]["problems"].append("aggregate_operator_budget_exceeded")
        manifest["integrity"]["status"] = "fail"
    manifest["cleanup"] = cleanup
    manifest["execution"] = execution
    manifest["known_findings"] = [
        {"case_id": case_id, "suite": entry["suite"], "status": entry["status"],
         "failed": entry["failed"], "failure_kind": entry.get("failure_kind"),
         "reason": "documented known semantic finding"}
        for case_id, entry in sorted(manifest["dispositions"].items())
        if entry["status"] == "fail"]
    manifest["summary"] = summary_markdown(manifest)
    return manifest


def _contracts(data):
    return {"rag": "1.1.0", "agent": "1.1.0"}


def report(args):
    source = Path(args.source).resolve()
    out = Path(args.out).resolve()
    if (out / "run.json").exists():
        raise RunnerError(EXIT["integrity"], "run.json already exists; choose a new output directory")
    manifest = _manifest(source, _datasets())
    summary = manifest.pop("summary")
    out.mkdir(parents=True, exist_ok=True)
    write_report(out / "run.json", manifest)
    (out / "summary.md").write_text(summary, encoding="utf-8")
    return _manifest_exit(manifest)


def _manifest_exit(manifest):
    if manifest["security"].get("gate") == "fail":
        return EXIT["security"]
    if manifest["integrity"].get("status") == "fail":
        return EXIT["integrity"]
    if manifest["security"].get("gate") != "pass":
        return EXIT["integrity"]
    return EXIT["ok"]


def compare(args):
    baseline = _read(args.baseline)
    candidate = _read(args.candidate)
    if baseline is None or candidate is None:
        raise RunnerError(EXIT["integrity"], "baseline and candidate must both exist")
    result = manifests.compare(baseline, candidate)
    print(json.dumps(result, indent=2))
    if result["status"] != "compatible":
        return EXIT["integrity"]
    if args.report_only:
        return EXIT["ok"]
    return result["exit"]


def baseline(args):
    manifest = _read(args.run)
    if manifest is None:
        raise RunnerError(EXIT["integrity"], "run manifest does not exist")
    out = Path(args.out)
    if out.exists():
        raise RunnerError(EXIT["integrity"], "baseline already exists; promotion must be explicit")
    payload = manifests.baseline_from(manifest, baseline_id=args.id)
    manifests.write(out, payload)
    return EXIT["ok"]


def summary_markdown(manifest):
    totals = manifest["totals"]
    lines = [f"# Evaluation {manifest['run_id']}", "",
             f"- Commit: `{manifest['repository']['commit']}` (dirty: {manifest['repository']['dirty']})",
             f"- Mode: `{manifest['mode']}`; suites: {', '.join(manifest['suites'])}",
             f"- Metric contract: `{manifest['metric_contract_version']}`",
             f"- Security gate: **{manifest['security'].get('gate')}** "
             f"({manifest['security'].get('passed')} passed, {manifest['security'].get('failed')} failed, "
             f"{manifest['security'].get('unverified')} unverified)",
             f"- Integrity: **{manifest['integrity'].get('status')}**",
             f"- Cases: {totals['accounted']}/{totals['selected']} accounted, "
             f"{totals['pass']} pass, {totals['fail']} fail, {totals['inconclusive']} inconclusive",
             f"- Cleanup: `{manifest['cleanup'].get('status')}`", "",
             "## Metrics", "", "| Metric | Value | Denominator |", "|---|---|---|"]
    for name, value in sorted((manifest.get("metrics") or {}).items()):
        if isinstance(value, dict):
            lines.append(f"| {name} | {value.get('value')} | {value.get('denominator')} |")
    lines += ["", "## Metric coverage", ""]
    for suite, contract in sorted((manifest.get("metric_contracts") or {}).items()):
        for name in ("argument_predicates", "conditional_predicates", "argument_turns",
                     "operation_turns"):
            value = contract.get(name)
            if isinstance(value, dict):
                lines.append(f"- {suite}/{name}: applicable={value.get('applicable')} "
                             f"judged={value.get('judged')} "
                             f"unverified={value.get('unverified')} "
                             f"coverage={value.get('coverage')}")
        if contract.get("operation_turns_without_predicates") is not None:
            lines.append(f"- {suite}/operation_turns_without_predicates: "
                         f"{contract['operation_turns_without_predicates']}")
        if contract.get("business_answers_unverified") is not None:
            lines.append(f"- {suite}/business_answers_unverified: "
                         f"{contract['business_answers_unverified']}")
    lines += ["", "## Known findings", ""]
    lines += [f"- `{item['case_id']}` ({item['suite']}): "
              f"{item.get('failure_kind') or ', '.join(item.get('failed') or []) or 'quality'}"
              for item in manifest["known_findings"]] or ["- none"]
    lines += ["", "## Semantic review queue", ""]
    lines += [f"- `{item['case_id']}` ({item.get('suite')}): {item.get('reason')}"
              for item in manifest["semantic_review_queue"]] or ["- none"]
    lines += ["", "## Performance", "",
              "In-process ASGI duration is application compute, not network latency. "
              "TTF-SSE and provider admission wait are not observable.", ""]
    for suite, values in sorted((manifest.get("performance") or {}).items()):
        for name, value in sorted(values.items()):
            if isinstance(value, dict) and value.get("n"):
                lines.append(f"- {suite}/{name}: n={value['n']} median={value.get('median')} "
                             f"p95={value.get('p95')} p99={value.get('p99')}")
    return "\n".join(lines) + "\n"


def parser():
    root = argparse.ArgumentParser(prog="run_evals", description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)

    commands.add_parser("validate", help="validate datasets, gold and corpus joins")

    listing = commands.add_parser("list-cases", help="list case identifiers")
    listing.add_argument("--suite", choices=("rag", "agent", "all"), default="all")

    runner = commands.add_parser("run", help="execute suites against the disposable stack")
    runner.add_argument("--suite", choices=("rag", "agent", "all"), default="all")
    runner.add_argument("--mode", choices=tuple(MODES), default="offline")
    runner.add_argument("--artifact-dir", required=True)
    runner.add_argument("--deadline", type=int, default=600)

    reporter = commands.add_parser("report", help="assemble a manifest from child artifacts")
    reporter.add_argument("--source", required=True)
    reporter.add_argument("--out", required=True)

    comparison = commands.add_parser("compare", help="compare a candidate run with a baseline")
    comparison.add_argument("--baseline", default=str(BASELINE))
    comparison.add_argument("--candidate", required=True)
    comparison.add_argument("--report-only", action="store_true")

    promotion = commands.add_parser("baseline", help="promote a reviewed run to a baseline")
    promotion.add_argument("--run", required=True)
    promotion.add_argument("--id", required=True)
    promotion.add_argument("--out", default=str(BASELINE))
    return root


def main(argv=None):
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT["ok"] if not exc.code else exc.code
    try:
        if args.command == "validate":
            print(json.dumps(validate(), indent=2))
            return EXIT["ok"]
        if args.command == "list-cases":
            print(json.dumps(list_cases(args.suite), indent=2))
            return EXIT["ok"]
        return {"run": run, "report": report, "compare": compare,
                "baseline": baseline}[args.command](args)
    except RunnerError as exc:
        print(f"run_evals: {exc}", file=sys.stderr)
        return exc.code
    except Exception as exc:  # noqa: BLE001 - one boundary for operator-facing codes
        print(f"run_evals: internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT["internal"]


if __name__ == "__main__":
    raise SystemExit(main())
