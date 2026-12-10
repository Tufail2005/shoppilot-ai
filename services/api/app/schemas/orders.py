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
