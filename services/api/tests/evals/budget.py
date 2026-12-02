"""Run-level caps in addition to the application's shared PostgreSQL permit."""

import time


LIVE_IDS = (
    "rag-01", "rag-21", "rag-22", "rag-23", "rag-28", "rag-41",
    "rag-33", "rag-38", "rag-39", "rag-29",
)
MAX_CASES = 10
MAX_LOGICAL = MAX_HTTP = 48
MAX_ESTIMATED = 200_000
DEADLINE_SECONDS = 600


class BudgetStop(RuntimeError):
    pass


class Budget:
    def __init__(self, *, logical=MAX_LOGICAL, http=MAX_HTTP, estimated=MAX_ESTIMATED,
                 deadline_seconds=DEADLINE_SECONDS, max_input=None):
        self.deadline = time.monotonic() + min(deadline_seconds, DEADLINE_SECONDS)
        self.max_logical = min(logical, MAX_LOGICAL)
        self.max_http = min(http, MAX_HTTP)
        self.max_estimated = min(estimated, MAX_ESTIMATED)
        self.max_input = max_input
        self.logical = self.http = self.estimated = 0
        self.admitted_estimated = 0
        self.actual = self.usage_reports = 0
        self.output_tokens = 0
        self.output_reports = 0
        self.admission_denials = 0
        self.rate_limited = 0
        self.cooldown_stops = 0
        self.in_flight_settlements = 0
        self.transport_seconds = []
        self.other_usage = {}
        self.statuses = []
        self.retry_after = None
        self.stop_reason = None

    def stop(self, reason):
        self.stop_reason = self.stop_reason or reason
        raise BudgetStop(self.stop_reason)

    def reserve(self, logical, http, estimated, seconds=0):
        if self.stop_reason:
            self.stop(self.stop_reason)
        if time.monotonic() + max(3, seconds) >= self.deadline:
            self.stop("evaluation_deadline")
        if (self.logical + logical > min(self.max_logical, MAX_LOGICAL)
                or self.http + http > min(self.max_http, MAX_HTTP)
                or self.estimated + estimated > min(self.max_estimated, MAX_ESTIMATED)):
            self.stop("evaluation_budget")

    def operation(self, input_bytes):
        estimated = input_bytes + 512
        if self.max_input is not None and estimated > self.max_input:
            self.stop("evaluation_operation_input_cap")
        self.reserve(1, 1, estimated)
        self.logical += 1
        self.estimated += estimated

    def attempt(self):
        self.reserve(0, 1, 0)
        self.http += 1

    def snapshot(self):
        return {
            "logical_operations": self.logical, "http_attempts": self.http,
            "admission_estimated_input_charge": self.estimated,
            "admitted_estimated_input_charge": self.admitted_estimated,
            "provider_reported_input_tokens": self.actual if self.usage_reports else None,
            "provider_reported_output_tokens": self.output_tokens if self.output_reports else None,
            "provider_other_usage": dict(self.other_usage),
            "provider_usage_reports": self.usage_reports,
            "admission_denials": self.admission_denials,
            "rate_limited_responses": self.rate_limited,
            "cooldown_stops": self.cooldown_stops,
            "in_flight_settlements": self.in_flight_settlements,
            "provider_transport_seconds": self.transport_seconds[:],
            "usage_source": "provider_reported" if self.usage_reports else
                            "admission_estimate" if self.estimated else "none",
            "http_statuses": self.statuses[:], "retry_after_seconds": self.retry_after,
        }


def delta(before, after):
    difference = {}
    for key, value in after.items():
        prior = before[key]
        if key == "http_statuses":
            difference[key] = value[len(prior):]
        elif key == "provider_transport_seconds":
            difference[key] = value[len(prior):]
        elif key == "provider_other_usage":
            difference[key] = {name: count - (prior or {}).get(name, 0) for name, count in value.items()}
        elif key == "usage_source":
            difference[key] = value
        elif key == "retry_after_seconds":
            difference[key] = value
        elif value is None:
            difference[key] = None
        else:
            difference[key] = value - (prior or 0)
    if not difference["provider_usage_reports"]:
        difference["provider_reported_input_tokens"] = None
        difference["provider_reported_output_tokens"] = None
        difference["usage_source"] = "none"
    return difference
