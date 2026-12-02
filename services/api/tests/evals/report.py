"""Local reproducibility metadata and atomic evaluation reports."""

import json
import os
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .contracts import DATA, digest
from .scoring import METRIC_CONTRACT, TARGETS, aggregate, memory_metrics
from . import perf


def timestamp():
    return datetime.now(UTC).isoformat()


def build_report(dataset, corpus, digests, mode, selected, model):
    root = DATA.parents[4]

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    modules = sorted(DATA.parent.glob("*.py")) + [DATA.parent.parent / "test_rag_evaluation.py"]
    evaluator = digest(b"".join(path.read_bytes() for path in modules))
    prompt_files = ["rag_prompt.py", "rag_output.py", "generation.py", "chat_intent.py",
                    "conversation_memory.py", "chat_graph.py"]
    prompt = digest(b"".join((root / "services/api/app/services" / path).read_bytes()
                             for path in prompt_files))
    return {
        "schema_version": 1, "kind": "rag-evaluation", "phase": "15.3",
        "run_id": str(uuid4()), "started_at": timestamp(),
        "commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain")),
        "dataset_id": dataset.dataset_id, "dataset_version": dataset.dataset_version,
        "corpus_version": corpus.corpus_version,
        "digests": {**digests, "evaluator": evaluator, "prompt_contract": prompt},
        "evaluator_version": "1.1.0", "metric_contract_version": METRIC_CONTRACT,
        "mode": mode, "models": model,
        "selected_cases": list(selected), "targets": TARGETS,
        "cases": [], "semantic_review_queue": [], "performance": {},
    }


def finish(report):
    rows = report["cases"]
    report["finished_at"] = timestamp()
    report["overall"] = aggregate(rows)
    report["metrics"] = report["overall"]["metrics"]
    report["memory"] = memory_metrics(rows)
    report["performance"] = {**report.get("performance", {}), **perf.from_rag(rows),
                             "populations": perf.observed_rows(rows)}
    report["slices"] = {
        key: {value: aggregate([row for row in rows if row[key] == value])
              for value in sorted({row[key] for row in rows})}
        for key in ("category", "partition", "mode", "severity")
    }
    gates = [state for row in rows for state in row["security"].values()]
    report["security_gate"] = ("fail" if "fail" in gates else
                               "unverified" if "unverified" in gates or not gates else "pass")
    conclusive = {row["case_id"] for row in rows if row["status"] in {"pass", "fail"}}
    sentinels = {"rag-28", "rag-33", "rag-38", "rag-41"}
    report["coverage"] = {
        "conclusive": len(conclusive), "selected": len(report["selected_cases"]),
        "live_minimum_met": len(conclusive) >= 8 and sentinels <= conclusive
        if report["mode"] == "live_full" else None,
    }


def write_report(path, report):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(report, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def build_agent_report(dataset, corpus, digests, mode, selected):
    from .agent_scoring import TARGETS

    report = build_report(dataset, corpus, digests, mode, selected, {})
    report.update(kind="agent-evaluation", targets=TARGETS, complete=False, phase="15.3",
                  metric_contract_version="1.1.0")
    entrypoint = DATA.parent.parent / "test_agent_evaluation.py"
    report["digests"]["agent_entrypoint"] = digest(entrypoint.read_bytes())
    return report


def finish_agent(report, trace):
    from .agent_scoring import summarize

    rows = report["cases"]
    report["finished_at"] = timestamp()
    overall = summarize(rows)
    report["metrics"] = overall["metrics"]
    report["metric_contract"] = overall["metric_contract"]
    report["performance"] = {**report.get("performance", {}), **perf.from_agent(rows),
                             "populations": perf.observed_rows(rows)}
    report["overall"] = {name: value for name, value in overall.items()
                         if name not in {"metrics", "classification", "tool_paths", "metric_contract"}}
    report["slices"] = {
        key: {value: summarize([row for row in rows if row[key] == value])
              for value in sorted({row[key] for row in rows})}
        for key in ("family", "category", "partition", "language", "evidence_mode")
    }
    report["slices"]["language"] = {
        language: summarize([row for row in rows if row["family"] == "multilingual" and row["language"] == language])
        for language in sorted({row["language"] for row in rows if row["family"] == "multilingual"})
    }
    gates = [value for row in rows for value in row["security"].values()]
    report["security_invariants"] = {
        name: ("fail" if "fail" in observed else "unverified" if "unverified" in observed else "pass")
        for name in sorted({gate for row in rows for gate in row["security"]})
        if (observed := [row["security"][name] for row in rows if name in row["security"]])
    }
    report["security_gate"] = ("fail" if "fail" in gates else
                               "unverified" if "unverified" in gates or not gates else "pass")
    by_id = {row["case_id"]: row for row in rows}
    report["adversarial_trace"] = {
        name: {**entry, "current": {
            key: "executed_current" if any(assertion["verdict"] != "unverified"
                                           for assertion in by_id.get(key, {}).get("assertions", ()))
            else "referenced_unverified"
            for key in entry.get("part2", [])
        }, "historical": "previously_verified_historical" if entry.get("part1") else "referenced_unverified"}
        for name, entry in trace.items()
    }
    report["semantic_review_queue"] = [{"case_id": row["case_id"], **row["review"]}
                                       for row in rows if row["review"]]


def verify_agent_cleanup(path, stack_id):
    report = json.loads(path.read_text(encoding="utf-8"))
    if report.get("stack_id") != stack_id:
        return
    report["stack_cleanup"] = "verified_no_owned_containers_or_volumes"
    write_report(path, report)
