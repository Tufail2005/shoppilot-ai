from datetime import date, timedelta
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Count = Annotated[int, Field(ge=0, le=2**53 - 1)]
Number = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Share = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Preset = Literal["1d", "7d", "30d"]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AnalyticsQuery(Closed):
    range: Preset = "30d"


def check_share(actual: float | None, numerator: int, denominator: int) -> None:
    if not denominator:
        if actual is None:
            return
    elif actual is not None and abs(actual - numerator / denominator) <= 0.000000501:
        return
    raise ValueError("Inconsistent ratio")


class Range(Closed):
    selection: Preset
    timezone: Literal["UTC"]
    start_at: AwareDatetime
    end_at: AwareDatetime
    as_of: AwareDatetime
    partial_last_day: Literal[False]

    @model_validator(mode="after")
    def utc_bounds(self):
        if any(value.utcoffset() != timedelta(0) for value in (self.start_at, self.end_at, self.as_of)):
            raise ValueError("Expected UTC timestamps")
        if not self.start_at <= self.end_at <= self.as_of or self.start_at.time() != self.start_at.min.time():
            raise ValueError("Invalid effective bounds")
        if (
            self.end_at.time() != self.end_at.min.time() or self.end_at.date() != self.as_of.date()
            or self.end_at - self.start_at != timedelta(days=int(self.selection[:-1]))
        ):
            raise ValueError("Inconsistent preset")
        return self


class Percentiles(Closed):
    n: Count
    median_seconds: Number | None
    p90_seconds: Number | None

    @model_validator(mode="after")
    def samples(self):
        median, p90 = self.median_seconds, self.p90_seconds
        if (self.n == 0 and median is None and p90 is None) or (
            self.n > 0 and median is not None and p90 is not None and median <= p90
        ):
            return self
        raise ValueError("Inconsistent percentile samples")


class ResolutionTime(Percentiles):
    missing_creation: Count
    invalid_duration: Count
    earlier_resolution_unobserved: Count

    def population(self) -> int:
        return self.n + self.missing_creation + self.invalid_duration + self.earlier_resolution_unobserved


class Tickets(Closed):
    created: Count
    first_recorded_resolved: Count
    resolution_events: Count
    reopen_events: Count
    close_events: Count
    resolution_time: ResolutionTime


class Attribution(Closed):
    total: Count
    ai_only: Count
    human_involved: Count
    unknown: Count
    ai_only_share: Share | None
    human_involved_share: Share | None
    unknown_share: Share | None
    known_share: Share | None

    @model_validator(mode="after")
    def reconcile(self):
        if self.total != self.ai_only + self.human_involved + self.unknown:
            raise ValueError("Inconsistent attribution")
        for actual, numerator in (
            (self.ai_only_share, self.ai_only), (self.human_involved_share, self.human_involved),
            (self.unknown_share, self.unknown), (self.known_share, self.ai_only + self.human_involved),
        ):
            check_share(actual, numerator, self.total)
        return self


class DecisionTime(Percentiles):
    excluded: Count


class Reviews(Closed):
    proposals: Count
    unique_tickets: Count
    approved: Count
    rejected: Count
    acknowledged: Count
    superseded: Count
    decision_time: DecisionTime

    @model_validator(mode="after")
    def reconcile(self):
        if self.unique_tickets > self.proposals or self.decision_time.n + self.decision_time.excluded != (
            self.approved + self.rejected + self.acknowledged
        ):
            raise ValueError("Inconsistent reviews")
        return self


class HumanActions(Closed):
    takeovers: Count
    public_replies: Count
    returns_to_ai: Count


class Human(HumanActions):
    tickets_with_action: Count


class Worker(Closed):
    retained_jobs_created: Count
    retained_jobs_first_claimed: Count
    succeeded: Count
    failed: Count
    cancelled: Count
    resolved: Count
    waiting_customer: Count
    escalated: Count
    claim_events: Count
    retry_scheduled_events: Count
    lease_expiry_recovery_events: Count

    @model_validator(mode="after")
    def reconcile(self):
        if self.succeeded != self.resolved + self.waiting_customer + self.escalated:
            raise ValueError("Inconsistent worker terminal outcomes")
        return self


class Feedback(Closed):
    eligible: Count
    rated: Count
    positive: Count
    negative: Count
    positive_share: Share | None
    rated_share: Share | None

    @model_validator(mode="after")
    def reconcile(self):
        if self.rated != self.positive + self.negative or self.rated > self.eligible:
            raise ValueError("Inconsistent feedback counts")
        check_share(self.positive_share, self.positive, self.rated)
        check_share(self.rated_share, self.rated, self.eligible)
        return self


class Chat(Closed):
    conversations_created: Count
    completed_turns: Count
    conversations_with_completed_turns: Count
    average_completed_turns: Number | None
    cited_replies: Count
    citation_share: Share | None
    feedback: Feedback

    @model_validator(mode="after")
    def reconcile(self):
        if not self.cited_replies <= self.completed_turns <= self.feedback.eligible or (
            self.conversations_with_completed_turns > self.completed_turns
            or bool(self.conversations_with_completed_turns) != bool(self.completed_turns)
        ):
            raise ValueError("Inconsistent chat counts")
        check_share(self.average_completed_turns, self.completed_turns, self.conversations_with_completed_turns)
        check_share(self.citation_share, self.cited_replies, self.completed_turns)
        return self


class Daily(Chat, HumanActions):
    date: date
    partial: Literal[False]
    tickets_created: Count
    first_recorded_resolved: Count
    resolution_events: Count
    reopen_events: Count
    close_events: Count
    resolution_time: ResolutionTime
    escalation_proposals: Count
    unique_escalated_tickets: Count
    approved: Count
    rejected: Count
    acknowledged: Count
    superseded: Count

    @model_validator(mode="after")
    def reconcile_day(self):
        if (self.resolution_time.population() != self.first_recorded_resolved
            or self.first_recorded_resolved > self.resolution_events
            or self.unique_escalated_tickets > self.escalation_proposals):
            raise ValueError("Inconsistent daily counts")
        return self


Scope = Literal["chat", "ticket_confirmation", "ticket_investigation"]
Tool = Literal[
    "search_products", "list_orders", "get_order", "list_tickets", "get_ticket",
    "check_return_policy", "calculate_refund", "create_ticket", "retrieve_public", "load_financial_facts",
]
Outcome = Literal[
    "ok", "empty", "incomplete", "created", "replayed", "invalid_input", "denied", "not_found",
    "ambiguous", "unsupported", "unavailable", "timeout", "cancelled",
]
TOOL_NAMES = {
    "chat": {"search_products", "list_orders", "get_order", "list_tickets", "get_ticket",
             "check_return_policy", "calculate_refund"},
    "ticket_confirmation": {"create_ticket"},
    "ticket_investigation": {"get_order", "search_products", "retrieve_public", "load_financial_facts",
                             "check_return_policy", "calculate_refund"},
}
LOOKUP_SUCCESS = {"ok", "empty", "incomplete"}
CONFIRM_SUCCESS = {"created", "replayed"}
EXECUTION_ISSUES = {"unavailable", "timeout"}
LOOKUP_OTHER = {"invalid_input", "denied", "not_found", "ambiguous", "unsupported", "cancelled"}
OUTCOMES = {
    "chat": LOOKUP_SUCCESS | EXECUTION_ISSUES | LOOKUP_OTHER,
    "ticket_confirmation": CONFIRM_SUCCESS | EXECUTION_ISSUES | LOOKUP_OTHER,
    "ticket_investigation": LOOKUP_SUCCESS | EXECUTION_ISSUES | {"denied"},
}


class ToolGroup(Closed):
    scope: Scope
    tool: Tool
    recorded: Annotated[Count, Field(gt=0)]
    outcomes: dict[Outcome, Annotated[Count, Field(gt=0)]]
    success_share: Share
    operational_issue_share: Share
    latency_n: Count
    mean_ms: Number | None
    median_ms: Number | None
    p95_ms: Number | None

    @model_validator(mode="after")
    def reconcile(self):
        if self.tool not in TOOL_NAMES[self.scope] or not self.outcomes.keys() <= OUTCOMES[self.scope]:
            raise ValueError("Invalid tool scope")
        if self.recorded != sum(self.outcomes.values()) or self.latency_n > self.recorded:
            raise ValueError("Inconsistent tool counts")
        stats = (self.mean_ms, self.median_ms, self.p95_ms)
        if any((value is None) != (self.latency_n == 0) for value in stats):
            raise ValueError("Inconsistent latency samples")
        if self.median_ms is not None and self.p95_ms is not None and self.median_ms > self.p95_ms:
            raise ValueError("Inconsistent latency percentiles")
        check_share(self.success_share, sum(self.outcomes.get(key, 0) for key in (
            "ok", "empty", "incomplete", "created", "replayed")), self.recorded)
        check_share(self.operational_issue_share, sum(self.outcomes.get(key, 0) for key in (
            "unavailable", "timeout")), self.recorded)
        return self


class WorkerWindow(Closed):
    start_at: AwareDatetime
    end_at: AwareDatetime


class Tools(Closed):
    worker_window: WorkerWindow | None
    excluded_unclassifiable: Count
    groups: Annotated[list[ToolGroup], Field(max_length=14)]

    @model_validator(mode="after")
    def reconcile(self):
        if len({(g.scope, g.tool) for g in self.groups}) != len(self.groups) or (
            self.worker_window is None and any(g.scope == "ticket_investigation" for g in self.groups)
        ):
            raise ValueError("Inconsistent tool groups")
        return self


class Provider(Closed):
    status: Literal["unavailable"]
    reason: Literal["no_durable_provider_history"]


class Evidence(Closed):
    status: Literal["full", "limited", "unavailable"]
    reason_codes: Annotated[list[Literal[
        "retained_rows", "recorded_transitions", "legacy_gaps", "ticket_linked", "recorded_receipts",
        "audit_events", "linked_replies", "current_ratings", "best_effort", "worker_retention",
        "no_durable_provider_history", "no_unified_security_ledger",
    ]], Field(min_length=1, max_length=2)]
    source_phase: Annotated[int, Field(ge=0, le=16)] | None
    covered_from: AwareDatetime | None


class Coverage(Closed):
    ticket_creation: Evidence
    resolution: Evidence
    escalations: Evidence
    human: Evidence
    worker: Evidence
    chat: Evidence
    feedback: Evidence
    tools: Evidence
    provider: Evidence
    security: Evidence


class AdminAnalyticsOut(Closed):
    range: Range
    tickets: Tickets
    attribution: Attribution
    escalations: Reviews
    human: Human
    worker: Worker
    chat: Chat
    daily: Annotated[list[Daily], Field(max_length=30)]
    tools: Tools
    provider: Provider
    coverage: Coverage

    @model_validator(mode="after")
    def reconcile(self):
        interval = self.range
        days = (interval.end_at.date() - interval.start_at.date()).days
        if days != len(self.daily) or any(
            row.date != interval.start_at.date() + timedelta(days=index)
            for index, row in enumerate(self.daily)
        ):
            raise ValueError("Inconsistent daily buckets")
        if not (self.attribution.total == self.tickets.first_recorded_resolved
                == self.tickets.resolution_time.population() <= self.tickets.resolution_events):
            raise ValueError("Inconsistent resolution populations")
        for total, daily_key in (
            (self.tickets.created, "tickets_created"), (self.tickets.resolution_events, "resolution_events"),
            (self.tickets.first_recorded_resolved, "first_recorded_resolved"),
            (self.tickets.reopen_events, "reopen_events"), (self.tickets.close_events, "close_events"),
            (self.escalations.proposals, "escalation_proposals"), (self.chat.completed_turns, "completed_turns"),
            (self.chat.conversations_created, "conversations_created"), (self.chat.cited_replies, "cited_replies"),
            (self.escalations.approved, "approved"), (self.escalations.rejected, "rejected"),
            (self.escalations.acknowledged, "acknowledged"), (self.escalations.superseded, "superseded"),
            (self.human.takeovers, "takeovers"), (self.human.public_replies, "public_replies"),
            (self.human.returns_to_ai, "returns_to_ai"),
        ):
            if total != sum(getattr(row, daily_key) for row in self.daily):
                raise ValueError("Inconsistent range counts")
        for key in ("eligible", "rated", "positive", "negative"):
            if getattr(self.chat.feedback, key) != sum(getattr(row.feedback, key) for row in self.daily):
                raise ValueError("Inconsistent range feedback")
        worker_start = max(interval.start_at, interval.as_of - timedelta(hours=720))
        window = self.tools.worker_window
        if worker_start < interval.end_at:
            if window is None or window.start_at != worker_start or window.end_at != interval.end_at:
                raise ValueError("Inconsistent worker coverage")
        elif window is not None:
            raise ValueError("Unexpected worker coverage")
        return self
