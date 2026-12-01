"""Invocation-local scope backed by a live PostgreSQL job claim."""

from uuid import UUID
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TicketClaim(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: UUID
    token: UUID = Field(repr=False)
    attempt: int = Field(ge=1, le=3, strict=True)
    queue_milliseconds: int = Field(default=0, ge=0, le=86_400_000, strict=True)


class TicketExecutionContext(BaseModel):
    """Validation of this value is not authorization; each SQL call fences again."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim: TicketClaim = Field(repr=False)
    ticket_id: UUID
    customer_id: UUID = Field(repr=False)
    order_id: UUID | None
    generation: int = Field(gt=0, strict=True)
    subject: str = Field(repr=False)
    description: str | None = Field(repr=False)
    reply: str | None = Field(repr=False)
    reply_kind: Literal["details", "order", "refund_confirmation"] | None = None
    reviewed_knowledge: bool = Field(default=False, strict=True)
    round: int = Field(ge=0, le=2, strict=True)
    # Part 4: the persisted successor scope. Ordinary Phase 12 jobs stay
    # "standard"; return-to-AI generations are restricted to "nonfinancial".
    work_scope: Literal["standard", "nonfinancial"] = "standard"
