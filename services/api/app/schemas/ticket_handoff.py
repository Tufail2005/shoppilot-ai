"""Phase 13 Part 4 administrator ticket handoff contracts."""

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.core.text_admission import reject_disallowed_control_characters
from app.schemas.escalations import DecisionReason
from app.schemas.tickets import TicketPriority, TicketStatus

ExpectedState = Annotated[
    str, Field(strict=True, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
]

# Mirrors shoppilot_ticket.admin_return_to_ai's closed reason vocabulary.
ReturnReason = Literal[
    "customer_followup",
    "previous_processing_failed",
    "handoff_complete",
]

AssignmentType = Literal["ai", "admin"]
HandoffProcessingState = Literal["idle", "queued", "processing", "paused"]
DecisionOutcome = Literal["approved", "rejected", "acknowledged"]


class HandoffAssignmentOut(BaseModel):
    type: AssignmentType
    admin_id: uuid.UUID | None


class HandoffProcessingOut(BaseModel):
    state: HandoffProcessingState
    latest_generation: int | None
    latest_job_status: str | None
    latest_job_outcome: str | None
    active: bool


class HandoffDecisionOut(BaseModel):
    outcome: DecisionOutcome
    action: str
    decided_at: datetime


class HandoffReviewOut(BaseModel):
    pending: bool
    pending_count: int
    latest_decision: HandoffDecisionOut | None


class HandoffResolutionOut(BaseModel):
    allowed: bool
    # Null when allowed; otherwise a closed machine-readable reason.
    blocked_reason: str | None


class HandoffReplyOut(BaseModel):
    can_message: bool
    can_request_reply: bool
    clarification_id: uuid.UUID | None
    awaiting_customer: bool


class HandoffTakeoverOut(BaseModel):
    eligible: bool
    reason: str | None


class HandoffReturnOut(BaseModel):
    eligible: bool
    reason: str | None
    input_message_id: uuid.UUID | None
    work_scope: Literal["nonfinancial"]


class HandoffStateOut(BaseModel):
    ticket_id: uuid.UUID
    status: TicketStatus
    priority: TicketPriority
    assignment: HandoffAssignmentOut
    # Concurrency marker only. It is not authorization and not eligibility proof.
    expected_state: str = Field(pattern=r"^[0-9a-f]{64}$")
    processing: HandoffProcessingOut
    review: HandoffReviewOut
    resolution: HandoffResolutionOut
    reply: HandoffReplyOut
    takeover: HandoffTakeoverOut
    return_to_ai: HandoffReturnOut


class TakeoverIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_state: ExpectedState
    client_request_id: uuid.UUID
    reason: DecisionReason | None = None


def _normalize_body(value: str) -> str:
    # Identical to shoppilot_ticket.normalize_message_body: ASCII whitespace
    # edges only. The admitted value is returned byte-for-byte; Phase 14.2
    # only rejects disallowed control and surrogate characters.
    trimmed = re.sub(r"^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$", "", value)
    return reject_disallowed_control_characters(trimmed)


MessageBody = Annotated[str, BeforeValidator(_normalize_body)]


class AdminTicketMessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_state: ExpectedState
    client_request_id: uuid.UUID
    visibility: Literal["customer", "internal"]
    content: MessageBody
    request_reply: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def check_body_and_reply(self):
        if not 1 <= len(self.content.encode("utf-8")) <= 3200:
            raise ValueError("Enter a message of at most 3,200 UTF-8 bytes.")
        if self.request_reply and self.visibility != "customer":
            raise ValueError("An internal note cannot request a customer reply.")
        return self


class ReturnToAiIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_state: ExpectedState
    client_request_id: uuid.UUID
    reason_code: ReturnReason
    note: DecisionReason | None = None
    input_message_id: uuid.UUID


class InvalidatedJobOut(BaseModel):
    id: uuid.UUID
    status: Literal["cancelled"]


class TakeoverOut(BaseModel):
    ticket_id: uuid.UUID
    status: TicketStatus
    assignment: HandoffAssignmentOut
    invalidated_job: InvalidatedJobOut | None
    superseded_escalation_ids: list[uuid.UUID]
    previous_status: TicketStatus
    previous_assignment: AssignmentType
    expected_state: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_request_id: uuid.UUID
    replayed: bool


class AdminMessageOut(BaseModel):
    id: uuid.UUID
    sender_type: Literal["admin"]
    sender_id: uuid.UUID
    is_internal: bool
    content: str


class AdminTicketMessageOut(BaseModel):
    ticket_id: uuid.UUID
    message: AdminMessageOut
    status: TicketStatus
    clarification_id: uuid.UUID | None
    expected_state: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_request_id: uuid.UUID
    replayed: bool


class ReturnJobOut(BaseModel):
    id: uuid.UUID
    generation: int
    source: Literal["return_to_ai"]
    work_scope: Literal["nonfinancial"]
    input_message_id: uuid.UUID


class ReturnToAiOut(BaseModel):
    ticket_id: uuid.UUID
    status: TicketStatus
    assignment: HandoffAssignmentOut
    job: ReturnJobOut
    superseded_escalation_ids: list[uuid.UUID]
    expected_state: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_request_id: uuid.UUID
    replayed: bool
