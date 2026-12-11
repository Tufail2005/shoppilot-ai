import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


OrderStatus = Literal["pending", "confirmed", "processing", "shipped", "delivered", "cancelled", "refunded"]
FulfilmentTargetStatus = Literal["processing", "shipped", "delivered"]


class AdminOrderStatusUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: FulfilmentTargetStatus


class OrderCreateItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    quantity: int = Field(..., ge=1, le=1000)
    expected_price: Decimal | None = Field(default=None, ge=0, decimal_places=2)


class OrderCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["cart", "buy_now"] = "cart"
    items: list[OrderCreateItemIn] = Field(..., min_length=1, max_length=100)
    client_request_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _reject_duplicate_products(self) -> "OrderCreateIn":
        seen: set[uuid.UUID] = set()
        for item in self.items:
            if item.product_id in seen:
                raise ValueError("Duplicate product_id in order items")
            seen.add(item.product_id)
        return self


class CustomerLabelOut(BaseModel):
    display_name: str | None


class OrderItemSummaryOut(BaseModel):
    line_count: int
    first_product_name: str | None


class OrderItemOut(BaseModel):
    """One line of an order.

    `price` is the historical purchase price stored on the order line.
    `line_total` is `price * quantity` computed in PostgreSQL numeric
    arithmetic, so no floating-point rounding is involved. `product_name`
    and `product_sku` are the current product attributes, not historical
    snapshots.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    product_id: uuid.UUID
    product_name: str
    product_sku: str
    quantity: int
    price: Decimal
    line_total: Decimal


class OrderOut(BaseModel):
    """Order summary. Lists return this shape and never include items."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    customer_id: uuid.UUID
    status: str
    total: Decimal
    currency: str = "USD"
    created_at: datetime
    expires_at: datetime | None = None


class OrderListItemOut(OrderOut):
    item_summary: OrderItemSummaryOut | None = None
    customer_label: CustomerLabelOut | None = None


class OrderDetailOut(OrderOut):
    items: list[OrderItemOut]
    customer_label: CustomerLabelOut | None = None


class OrderListOut(BaseModel):
    items: list[OrderListItemOut]
    total: int
    limit: int
    offset: int


class OrderCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_request_id: uuid.UUID
    reason: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def _validate_reason(self) -> "OrderCancelIn":
        if self.reason is None:
            return self
        trimmed = self.reason.strip()
        if not trimmed:
            raise ValueError("reason cannot be blank")
        if len(trimmed.encode("utf-8")) > 500:
            raise ValueError("reason exceeds 500 bytes")
        self.reason = trimmed
        return self


class RefundDecisionSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_id: uuid.UUID
    currency: str
    calculated_amount: Decimal
    reserved_amount: Decimal
    disposition: Literal["pending_review", "internally_approved", "rejected"]
    reason: str
    settlement: Literal["not_settled", "pending_settlement", "settled", "failed"]
    settled_at: datetime | None = None
    settlement_ref: str | None = None
    escalation_id: uuid.UUID | None = None
    decided_at: datetime


class OrderCancellationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order: OrderOut
    stock_restored: bool
    refund_decision: RefundDecisionSummaryOut | None = None
    replayed: bool = False


class OrderReturnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_request_id: uuid.UUID
    reason: str = Field(..., min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _validate_reason(self) -> "OrderReturnIn":
        trimmed = self.reason.strip()
        if not trimmed:
            raise ValueError("reason cannot be blank")
        if len(trimmed) > 1000:
            raise ValueError("reason exceeds 1000 characters")
        self.reason = trimmed
        return self


class ReturnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_id: uuid.UUID
    customer_id: uuid.UUID
    ticket_id: uuid.UUID | None = None
    reason: str
    status: Literal["requested", "approved", "rejected", "completed"]
    inventory_disposition: Literal["pending_inspection", "restocked", "damaged_discarded"]
    restocked_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class OrderReturnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    return_request: ReturnOut
    order: OrderOut
    refund_decision: RefundDecisionSummaryOut
    replayed: bool = False


ReturnInventoryDisposition = Literal["restocked", "damaged_discarded"]


class AdminReturnDispositionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    disposition: ReturnInventoryDisposition


class OrderCancellationSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    reason: str | None = None
    created_at: datetime


class OrderLifecycleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: uuid.UUID
    cancellation: OrderCancellationSummaryOut | None = None
    returns: list[ReturnOut] = Field(default_factory=list)
    refund_decisions: list[RefundDecisionSummaryOut] = Field(default_factory=list)


class AdminRefundReconcileIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=50, ge=1, le=100)


class AdminRefundReconcileItemOut(BaseModel):
    refund_decision_id: uuid.UUID
    order_id: uuid.UUID
    source_type: str
    currency: Literal["USD", "INR"]
    calculated_amount: Decimal
    disposition: str
    settlement: Literal["not_settled", "pending_settlement", "settled", "failed"]
    settled_at: datetime | None = None
    settlement_ref: str | None = None
    order_status: str


class AdminRefundReconcileOut(BaseModel):
    settled_count: int
    items: list[AdminRefundReconcileItemOut]
