from datetime import date, datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
)

DocumentStatus = Literal["processing", "ready", "failed"]
ClaimObservation = Literal["live", "expired", "unclaimed"]
BudgetScope = Literal["generation", "embedding"]


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _timestamp_input(value: object) -> datetime:
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    if isinstance(value, datetime):
        return value
    raise ValueError("Expected a timestamp")


Count = Annotated[int, Field(strict=True, ge=0)]
Positive = Annotated[int, Field(strict=True, gt=0)]
Timestamp = Annotated[AwareDatetime, BeforeValidator(_timestamp_input), AfterValidator(_utc)]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AdminDocumentOut(_Closed):
    id: UUID
    title: str
    visibility: Literal["public", "internal"]
    status: DocumentStatus
    version: Positive
    created_at: Timestamp
    updated_at: Timestamp
    failure_stage: str | None
    failure_message: str | None = None
    ingestion_claim: ClaimObservation | None


class AdminDocumentListOut(_Closed):
    as_of: Timestamp
    limit: Annotated[int, Field(strict=True, ge=1, le=50)]
    offset: Annotated[int, Field(strict=True, ge=0, le=100000)]
    total: Count
    items: list[AdminDocumentOut]


class QueueDiagnostic(_Closed):
    ticket_id: UUID
    generation: Positive
    status: Literal["queued", "running"]
    attempt_count: Count
    available_at: Timestamp
    lease_expires_at: Timestamp | None
    failure_code: str | None
    updated_at: Timestamp


class QueueOut(_Closed):
    active: Count
    due_queued: Count
    delayed_queued: Count
    running_live: Count
    running_expired: Count
    paused: Count
    global_limit: Count | None
    available_slots: Count | None
    diagnostics: Annotated[list[QueueDiagnostic], Field(max_length=10)]


class BudgetPolicy(_Closed):
    model: str
    rpm: Positive
    tpm: Positive
    rpd: Positive | None
    max_active: Positive
    minute_resets_at: Timestamp
    pacific_day: date
    day_resets_at: Timestamp
    requests_minute: Count
    charged_input_tokens_minute: Count
    requests_day: Count
    active_permits: Count
    cooldown_state: Literal["none", "active", "expired"]
    cooldown_until: Timestamp | None


class BudgetEntry(_Closed):
    scope: BudgetScope
    state: Literal["configured", "not_configured"]
    policy: BudgetPolicy | None


class IngestionDuration(_Closed):
    count: Count
    sum_seconds: float
    max_seconds: float


class ServingApiMetrics(_Closed):
    as_of: Timestamp
    provider_logical_calls: Count
    retry_failures: dict[Literal["timeout", "rate_limited", "transient", "fatal"], Count]
    guardrail_observations: dict[
        Literal["provider_budget", "provider_cooldown", "provider_budget_unavailable"], Count
    ]
    ingestion_outcomes: dict[Literal["succeeded", "failed", "caller_cancelled"], Count]
    ingestion_durations: dict[Literal["succeeded", "failed", "caller_cancelled"], IngestionDuration]


class AIOperationsOut(_Closed):
    as_of: Timestamp
    queue: QueueOut
    budgets: Annotated[list[BudgetEntry], Field(min_length=2, max_length=2)]
    worker_health: Literal["unknown"]
    metrics: ServingApiMetrics | None
