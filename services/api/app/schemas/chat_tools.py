import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.orders import OrderStatus as OrderStatus
from app.schemas.tickets import validate_ticket_text


class StrictToolModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)


TicketStatus = Literal["open", "in_progress", "waiting_customer", "escalated", "resolved", "closed"]
Currency = Literal["INR", "USD"]
UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
CanonicalUUID = Annotated[str, StringConstraints(pattern=f"^{UUID_PATTERN}$", min_length=36, max_length=36)]
Price = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,10}(\.[0-9]{1,2})?$", max_length=13)]
Money = Annotated[Decimal, Field(ge=0, max_digits=26, decimal_places=2)]
Position = Annotated[int, Field(ge=1, le=10)]


def valid_iso_date(value: str) -> str:
    date.fromisoformat(value)
    return value


ISODate = Annotated[
    str,
    StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$", min_length=10, max_length=10),
    AfterValidator(valid_iso_date),
]


def safe_text(value: str, maximum: int) -> str:
    if not 1 <= len(value.encode("utf-8")) <= maximum or any(
        unicodedata.category(char).startswith("C") or char in "\u2028\u2029" for char in value
    ):
        raise ValueError("Invalid tool text")
    return value


def search_term(value: str, maximum: int) -> str:
    safe_text(value, maximum)
    return safe_text(value.strip(), maximum)


class Page(StrictToolModel):
    limit: Annotated[int, Field(ge=1, le=10)] = 5
    offset: Annotated[int, Field(ge=0, le=1000)] = 0

    @model_validator(mode="before")
    @classmethod
    def no_explicit_null(cls, data):
        if isinstance(data, dict) and any(value is None for value in data.values()):
            raise ValueError("Omit unused filters")
        return data


class LowerPrice(StrictToolModel):
    amount: Price
    comparison: Literal["gt", "gte"]


class UpperPrice(StrictToolModel):
    amount: Price
    comparison: Literal["lt", "lte"]


class ProductSearch(Page):
    query: Annotated[str, StringConstraints(max_length=160), AfterValidator(lambda v: search_term(v, 160))] | None = None
    category: Annotated[str, StringConstraints(max_length=80), AfterValidator(lambda v: search_term(v, 80))] | None = None
    min_price: LowerPrice | None = None
    max_price: UpperPrice | None = None

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        if self.min_price and self.max_price:
            lower, upper = Decimal(self.min_price.amount), Decimal(self.max_price.amount)
            if lower > upper or (lower == upper and (
                self.min_price.comparison == "gt" or self.max_price.comparison == "lt"
            )):
                raise ValueError("Invalid price range")
        return self


class OrderList(Page):
    status: OrderStatus | None = None
    date_from: ISODate | None = None
    date_to: ISODate | None = None

    @model_validator(mode="after")
    def valid_date_range(self) -> Self:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("Invalid date range")
        return self


class TicketList(Page):
    status: TicketStatus | None = None


class ByID(StrictToolModel):
    by: Literal["id"]
    id: CanonicalUUID


class Latest(StrictToolModel):
    by: Literal["latest"]


class SoleOpen(StrictToolModel):
    by: Literal["sole_open"]


class Reference(StrictToolModel):
    by: Literal["reference"]
    position: Position | None = None

    @model_validator(mode="after")
    def omit_unused_position(self) -> Self:
        if "position" in self.model_fields_set and self.position is None:
            raise ValueError("Omit unused position")
        return self


class OrderLookup(StrictToolModel):
    selector: Annotated[ByID | Latest | Reference, Field(discriminator="by")]


class TicketLookup(StrictToolModel):
    selector: Annotated[ByID | Latest | SoleOpen | Reference, Field(discriminator="by")]
    include_messages: bool = False


class ConfirmTicket(StrictToolModel):
    subject: Annotated[str, StringConstraints(min_length=3, max_length=200), AfterValidator(validate_ticket_text)]
    description: Annotated[str, StringConstraints(max_length=5000), AfterValidator(validate_ticket_text)] | None
    order_id: UUID | None
    client_request_id: UUID


class Product(StrictToolModel):
    id: UUID
    sku: str
    name: str
    category: str | None
    price: Money
    currency: Currency
    stock: Annotated[int, Field(ge=0)]


class Order(StrictToolModel):
    id: UUID
    status: OrderStatus
    total: Money
    currency: Currency
    created_at: datetime


class Ticket(StrictToolModel):
    id: UUID
    subject: str
    status: TicketStatus
    created_at: datetime
    updated_at: datetime


class Records[T](Page):
    rows: Annotated[tuple[T, ...], Field(min_length=1, max_length=10)]
    has_more: bool


class OrderItem(StrictToolModel):
    id: UUID
    product_id: UUID
    current_name: str
    current_sku: str
    quantity: Annotated[int, Field(gt=0)]
    unit_price_at_purchase: Money
    line_total: Money


class OrderDetail(Order):
    items: Annotated[tuple[OrderItem, ...], Field(max_length=20)]
    has_more_items: bool
    payment_status: Literal["pending", "succeeded", "failed", "expired"] | None = None


class TicketMessage(StrictToolModel):
    sender_type: Literal["customer", "admin", "ai"]
    excerpt: str
    created_at: datetime


class TicketDetail(Ticket):
    messages: Annotated[tuple[TicketMessage, ...], Field(max_length=10)] | None
    has_more_visible_messages: bool


class TicketCreated(StrictToolModel):
    id: UUID
    status: TicketStatus
    created_at: datetime
    disposition: Literal["created", "replayed"]


class ReturnPolicy(StrictToolModel):
    order_id: UUID
    order_status: OrderStatus
    eligibility: Literal["eligible", "ineligible", "undetermined"] = "undetermined"
    reason_code: str | None = None
    window_days: int | None = None
    return_deadline_date: date | None = None
    reasons: tuple[Literal[
        "unsupported_policy", "unknown_applicability", "missing_delivery_time",
        "missing_item_condition", "missing_packaging", "missing_restriction_facts",
        "unknown_previous_returns", "conflicting_evidence",
    ], ...] = ()


class RefundBasis(StrictToolModel):
    order_id: UUID
    order_status: OrderStatus
    recorded_order_total: Money
    historical_merchandise_subtotal: Money | None = None
    estimate: None = None
    maximum_refundable: None = None
    currency: Currency
    reasons: tuple[Literal["missing_financial_data", "incomplete_merchandise_basis"], ...]


class RefundStatus(StrictToolModel):
    order_id: UUID
    order_status: OrderStatus
    payment_status: Literal["pending", "succeeded", "failed", "expired"] | None = None
    has_refund_decision: bool
    refund_amount: Money | None = None
    currency: Currency
    disposition: Literal["internally_approved", "pending_review", "approved", "rejected"] | None = None
    settlement: Literal["not_settled", "pending_settlement", "settled", "failed"] | None = None
    settlement_ref: str | None = None
    escalation_status: Literal["open", "approved", "rejected"] | None = None
    source_type: Literal["order_cancellation", "order_return", "ticket_refund"] | None = None
    return_status: str | None = None
    inventory_disposition: str | None = None


type ReadFailure = Literal[
    "empty", "invalid_input", "denied", "not_found", "ambiguous",
    "unsupported", "unavailable", "timeout", "cancelled",
]


class NoData(StrictToolModel):
    outcome: ReadFailure


class Success[T](StrictToolModel):
    outcome: Literal["ok", "incomplete"]
    payload: T


def contains_uuid(question: str, identifier: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(identifier)}(?![\w-])", question, re.I) is not None
