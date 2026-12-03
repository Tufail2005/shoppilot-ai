from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _timestamp_input(value: object) -> datetime:
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    if isinstance(value, datetime):
        return value
    raise ValueError("Expected a timestamp")


Count = Annotated[int, Field(strict=True, ge=0)]
Timestamp = Annotated[AwareDatetime, BeforeValidator(_timestamp_input), AfterValidator(_utc)]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TicketCounts(_Closed):
    open: Count
    in_progress: Count
    waiting_customer: Count
    escalated: Count
    resolved: Count
    closed: Count


class AssignmentCounts(_Closed):
    ai: Count
    admin: Count


class TicketOverview(_Closed):
    by_status: TicketCounts
    by_assignment: AssignmentCounts


class EscalationPreview(_Closed):
    id: UUID
    created_at: Timestamp


class EscalationOverview(_Closed):
    pending: Count
    recent_pending: list[EscalationPreview] = Field(max_length=5)


class JobOverview(_Closed):
    due_queued: Count
    delayed_queued: Count
    running_live: Count
    running_expired: Count
    paused: Count


class DocumentOverview(_Closed):
    ready: Count
    processing: Count
    failed: Count


class AdminOverviewOut(_Closed):
    as_of: Timestamp
    tickets: TicketOverview
    escalations: EscalationOverview
    jobs: JobOverview
    documents: DocumentOverview
