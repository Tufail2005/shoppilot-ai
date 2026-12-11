"""Administrator escalation review and human decision contracts."""

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_serializer

from app.core.text_admission import reject_disallowed_control_characters

# Mirrors public.escalation_status plus the Phase 13 review value.
EscalationStatus = Literal[
    "pending",
    "approved",
    "rejected",
    "acknowledged",
    "superseded",
    "resolved",
]

# Ticket-linked escalation types are constrained by escalations_scope_shape.
EscalationType = Literal[
    "verify_facts",
    "support_remedy",
    "refund_decision",
    "fulfillment_review",
]

EscalationAction = Literal["approve", "reject", "acknowledge"]

EscalationReviewState = Literal[
    "actionable",
    "stale",
    "invalid",
    "terminal",
    "legacy",
]


class EscalationReviewOut(BaseModel):
    state: EscalationReviewState
    # Potential human review actions only. An empty list means the proposal
    # must not be acted on. Never an executable financial authorization.
    actions: list[EscalationAction]
    # True only when a future decision could authorize an internal synthetic
    # reservation under the current gate. Settlement is never implied.
    financial_execution_available: bool
    financial_mode_enabled: bool


class EscalationProposalOut(BaseModel):
    required_decision: EscalationType | None
    reason: str | None
    order_id: uuid.UUID | None
    # Optimistic concurrency marker. Not authorization, not eligibility proof.
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class EscalationTicketOut(BaseModel):
    id: uuid.UUID
    subject: str
    status: str
    priority: str
    assigned_to_type: str
    assigned_admin_id: uuid.UUID | None
    order_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class EscalationOrderOut(BaseModel):
    id: uuid.UUID
    status: str
    total: str
    created_at: datetime


class EscalationJobOut(BaseModel):
    id: uuid.UUID
    generation: int
    status: str
    outcome: str | None
    created_at: datetime
    completed_at: datetime | None


class EscalationRefundOut(BaseModel):
    decision_id: uuid.UUID
    disposition: str
    reason: str
    currency: str
    calculated_amount: str | None
    reserved_amount: str
    settlement: str
    settled_at: datetime | None = None
    settlement_ref: str | None = None
    decided_at: datetime
    facts_revision: int | None = None
    policy_id: uuid.UUID | None = None
    policy_version: int | None = None


class EscalationCitationOut(BaseModel):
    document_id: uuid.UUID
    chunk_id: uuid.UUID
    document_title: str = Field(max_length=200)


class EscalationMessageOut(BaseModel):
    id: uuid.UUID
    content: str
    citations: list[EscalationCitationOut] | None
    created_at: datetime


class EscalationQueueItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    scope: Literal["ticket", "commerce"]
    type: str
    status: str
    ticket_id: uuid.UUID | None = None
    ticket_status: str | None = None
    order_id: uuid.UUID | None = None
    source_type: str | None = None
    reason: str | None
    review_state: EscalationReviewState
    actions: list[EscalationAction]
    created_at: datetime
    resolved_at: datetime | None


class EscalationListOut(BaseModel):
    items: list[EscalationQueueItemOut]
    total: int
    limit: int
    offset: int


class EscalationDetailOut(BaseModel):
    id: uuid.UUID
    scope: Literal["ticket", "commerce", "conversation"]
    type: str
    status: str
    created_at: datetime
    resolved_at: datetime | None
    resolved_by: uuid.UUID | None
    proposal: EscalationProposalOut
    review: EscalationReviewOut
    ticket: EscalationTicketOut | None
    order: EscalationOrderOut | None
    refund: EscalationRefundOut | None
    job: EscalationJobOut | None
    message: EscalationMessageOut | None


def _normalize_decision_reason(value):
    if isinstance(value, str):
        if "\x00" in value or any("\ud800" <= char <= "\udfff" for char in value):
            raise ValueError("Invalid Unicode in decision reason")
        normalized = re.sub(r"[ \t\n\r\f\v]+", " ", value).strip(" ")
        # Phase 14.2: the existing whitespace contract stays; control
        # characters are rejected, never rewritten.
        return reject_disallowed_control_characters(normalized)
    return value


DecisionReason = Annotated[
    str, Field(strict=True, min_length=3, max_length=500), BeforeValidator(_normalize_decision_reason)
]


class EscalationDecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_fingerprint: str = Field(strict=True, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    client_request_id: uuid.UUID
    reason: DecisionReason | None = None


class EscalationRejectIn(EscalationDecisionIn):
    reason: DecisionReason


DecisionOutcome = Literal["approved", "rejected", "acknowledged"]


class DecisionRefundOut(BaseModel):
    decision_id: uuid.UUID
    disposition: Literal["internally_approved", "rejected"]
    reason: Literal["human_approved", "human_rejected", "within_limit"]
    currency: Literal["USD", "INR"]
    calculated_amount: str
    reserved_amount: str
    settlement: Literal["not_settled", "pending_settlement", "settled", "failed"]
    settled_at: datetime | None = None
    settlement_ref: str | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if data.get("settled_at") is None:
            data.pop("settled_at", None)
        if data.get("settlement_ref") is None:
            data.pop("settlement_ref", None)
        return data


class DecisionMessageOut(BaseModel):
    id: uuid.UUID


class EscalationDecisionOut(BaseModel):
    decision_id: uuid.UUID
    escalation_id: uuid.UUID
    action: EscalationAction
    outcome: DecisionOutcome
    status: DecisionOutcome
    client_request_id: uuid.UUID
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    replayed: bool
    reason_present: bool
    decided_at: datetime
    refund: DecisionRefundOut | None
    message: DecisionMessageOut | None = None
