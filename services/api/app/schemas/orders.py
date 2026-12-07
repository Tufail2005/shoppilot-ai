import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


OrderStatus = Literal["pending", "confirmed", "processing", "shipped", "delivered", "cancelled", "refunded"]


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
    created_at: datetime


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
