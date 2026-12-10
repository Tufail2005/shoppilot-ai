import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.orders import OrderOut


PaymentOutcome = Literal["succeeded", "failed"]
PaymentStatus = Literal["pending", "succeeded", "failed"]


class PaymentSimulateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: PaymentOutcome
    client_request_id: uuid.UUID
    failure_reason: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def _validate_failure_reason(self) -> "PaymentSimulateIn":
        if self.failure_reason is None:
            return self
        if self.outcome != "failed":
            raise ValueError("failure_reason is only allowed when outcome is 'failed'")
        trimmed = self.failure_reason.strip()
        if not trimmed:
            raise ValueError("failure_reason cannot be blank")
        if len(trimmed.encode("utf-8")) > 500:
            raise ValueError("failure_reason exceeds 500 bytes")
        self.failure_reason = trimmed
        return self


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_id: uuid.UUID
    customer_id: uuid.UUID
    amount: Decimal
    currency: str
    status: PaymentStatus
    failure_reason: str | None = None
    client_request_id: uuid.UUID
    created_at: datetime


class PaymentSimulationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment: PaymentOut
    order: OrderOut
    replayed: bool = False


class PaymentListOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    items: list[PaymentOut]
