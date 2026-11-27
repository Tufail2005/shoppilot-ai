import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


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


class OrderDetailOut(OrderOut):
    items: list[OrderItemOut]


class OrderListOut(BaseModel):
    items: list[OrderOut]
    total: int
    limit: int
    offset: int
