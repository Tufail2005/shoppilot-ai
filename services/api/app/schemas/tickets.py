import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


# Mirrors public.ticket_status. The database enum remains the storage
# contract; this Literal is what turns an unknown value into HTTP 422
# before any SQL runs.
TicketStatus = Literal[
    "open",
    "in_progress",
    "waiting_customer",
    "escalated",
    "resolved",
    "closed",
]

# Mirrors public.ticket_priority.
TicketPriority = Literal["low", "medium", "high", "urgent"]

# Mirrors public.ticket_message_sender.
TicketMessageSender = Literal["customer", "ai", "admin"]


class TicketOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    customer_id: uuid.UUID
    order_id: uuid.UUID | None
    subject: str
    description: str | None
    status: TicketStatus
    priority: TicketPriority
    assigned_to_type: Literal["ai", "admin"]
    assigned_admin_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class TicketListOut(BaseModel):
    items: list[TicketOut]
    total: int
    limit: int
    offset: int


def validate_ticket_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Ticket text contains an invalid character")
    value.encode("utf-8")
    return value


class TicketCreateIn(BaseModel):
    # Clients must not be allowed to submit customer_id or role.
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=3, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    order_id: uuid.UUID | None = None
    client_request_id: uuid.UUID | None = Field(
        default=None,
        description="Reuse with the same normalized payload to retry one creation attempt.",
    )

    @field_validator("subject", mode="before")
    @classmethod
    def strip_subject(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("description", mode="before")
    @classmethod
    def strip_description(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("subject", "description")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        return validate_ticket_text(value) if value is not None else None


class TicketPatchIn(BaseModel):
    # Assignment is backend-owned; only status and priority are mutable.
    model_config = ConfigDict(extra="forbid")

    status: TicketStatus | None = None
    priority: TicketPriority | None = None


class TicketMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ticket_id: uuid.UUID
    sender_type: TicketMessageSender
    # Nullable for humans: account deletion keeps the message and clears
    # the attribution. AI messages never carry a profile id.
    sender_id: uuid.UUID | None
    content: str
    is_internal: bool
    created_at: datetime


class TicketMessageListOut(BaseModel):
    items: list[TicketMessageOut]
    total: int
    limit: int
    offset: int
