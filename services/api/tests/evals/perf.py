"""Approved latency statistics over observations the evaluation already makes.

No production instrumentation is added. In-process ASGI request time is application
compute, not network latency; first SSE content and admission wait are not observed.
"""

import math
import statistics

P99_MINIMUM = 100
STABLE_MINIMUM = 30
NOT_OBSERVABLE = ("ttf_sse_seconds", "provider_admission_wait_seconds", "queue_wait_seconds")


def summary(values, *, category, population="successful"):
    samples = sorted(float(value) for value in values)
    count = len(samples)
    if not count:
        return {"category": category, "population": population, "n": 0, "values": []}
    return {
        "category": category,
        "population": population,
        "n": count,
        "min": samples[0],
        "max": samples[-1],
        "mean": statistics.fmean(samples),
        "median": statistics.median(samples),
        "p95": samples[math.ceil(0.95 * count) - 1],
        "p99": samples[math.ceil(0.99 * count) - 1] if count >= P99_MINIMUM else None,
        "stable": count >= STABLE_MINIMUM,
        "values": samples if count < 10 else None,
    }


def _collect(rows, extract, category, population="successful"):
    values = []
    for row in rows:
        if row.get("status") in {"fail", "inconclusive", "blocked"}:
            continue
        values.extend(extract(row))
    return summary(values, category=category, population=population)


def from_rag(rows):
    def performance(row, key):
        return row.get("performance", {}).get(key, [])

    return {
        "in_process_request": _collect(rows, lambda row: performance(row, "request_seconds"),
                                       "in_process_request"),
        "retrieval": _collect(rows, lambda row: performance(row, "retrieval_seconds"), "retrieval"),
        "scenario": _collect(rows, lambda row: [row["elapsed_seconds"]]
                             if row.get("elapsed_seconds") is not None else [], "scenario"),
        "not_observable": list(NOT_OBSERVABLE),
        "note": "In-process ASGI duration is application compute, not network latency.",
    }


def from_agent(rows):
    def observation(row):
        return row.get("observation", {})

    def tools(row):
        return [value for turn in observation(row).values()
                if isinstance(turn, dict) for value in turn.get("tool_seconds", [])]

    def worker(row):
        value = observation(row).get("performance", {}).get("worker_once_seconds")
        return [value] if value is not None else []

    def administrator(row):
        value = observation(row).get("performance", {}).get("administrator_action_seconds")
        return [value] if value is not None else []

    transport = [value for row in rows
                 for value in row.get("provider", {}).get("provider_transport_seconds", [])]
    return {
        "tool_execution": _collect(rows, tools, "tool_execution"),
        "worker_execution": _collect(rows, worker, "worker_execution"),
        "administrator_action": _collect(rows, administrator, "administrator_action"),
        "scenario": _collect(rows, lambda row: [row["observation"]["latency_seconds"]]
                             if row.get("observation", {}).get("latency_seconds") is not None else [],
                             "scenario"),
        "provider_transport": summary(transport, category="provider_transport",
                                      population="live_provider"),
        "not_observable": list(NOT_OBSERVABLE),
    }


def observed_rows(rows):
    """Separate the populations that must never be pooled."""
    return {
        "successful": sum(row.get("status") == "pass" for row in rows),
        "failed": sum(row.get("status") == "fail" for row in rows),
        "inconclusive": sum(row.get("status") == "inconclusive" for row in rows),
        "blocked": sum(row.get("status") == "blocked" for row in rows),
        "fault_control": sum("fault" in str(row.get("workflow_goal")) for row in rows),
        "infrastructure": sum(bool(row.get("observation", {}).get("infrastructure")) for row in rows),
    }
