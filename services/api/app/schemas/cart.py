import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class CartItemAddIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    quantity: int = Field(default=1, ge=1, le=1000)


class CartItemUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity: int = Field(..., ge=1, le=1000)


class CartItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    product_id: uuid.UUID
    product_sku: str
    product_name: str
    unit_price: Decimal
    currency: str = "INR"
    quantity: int
    available_stock: int
    subtotal: Decimal
    created_at: datetime
    updated_at: datetime


class CartOut(BaseModel):
    items: list[CartItemOut]
    currency: str = "INR"
    item_count: int
    total_amount: Decimal
