"""Phase 7 chat request and response contracts.

The request schemas accept nothing but the documented fields
(``extra="forbid"``): no ``user_id``, ``role``, ``citations`` or
assistant identity can be supplied by a client.

UUID fields deliberately use Pydantic's default (lax) UUID validation:
a JSON body can only deliver a UUID as a string, and a global
``strict=True`` would reject those legitimate representations. The
message body reuses the Phase 6.4 :func:`validate_rag_query` rule so the
3200 UTF-8-byte and nonblank limits stay identical to ``/rag/query``.
"""

import json
import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from app.schemas.rag import RagCitationOut, validate_rag_query


DEFAULT_CONVERSATION_PAGE_SIZE = 20
DEFAULT_MESSAGE_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100

# The only roles Phase 7 reads or writes.
ChatRole = Literal["user", "assistant"]
FeedbackRating = Literal[-1, 1]

_CITATIONS_ADAPTER = TypeAdapter(list[RagCitationOut])


def parse_citations(value: object) -> list[RagCitationOut]:
    """Validate a stored citation snapshot; never fabricate a citation.

    The value is written by the backend from a validated
    :class:`~app.services.generation.RagAnswer`, so invalid JSON means
    corruption. Returning an empty list is safer than rendering a
    malformed reference as a trustworthy source.
    """

    if value is None:
        return []

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []

    try:
        return _CITATIONS_ADAPTER.validate_python(value)
    except ValueError:
        return []


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str | None
    created_at: datetime
    updated_at: datetime


class ConversationListOut(BaseModel):
    items: list[ConversationOut]
    total: int
    limit: int
    offset: int


class MessageOut(BaseModel):
    id: uuid.UUID
    role: ChatRole
    content: str
    citations: list[RagCitationOut]
    created_at: datetime
    feedback_rating: FeedbackRating | None
    client_message_id: uuid.UUID | None
    reply_to_message_id: uuid.UUID | None


class MessageListOut(BaseModel):
    items: list[MessageOut]
    total: int
    limit: int
    offset: int


class ConfirmationActionIn(BaseModel):
    """Explicit UI confirmation or rejection payload bound to a pending confirmation."""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: uuid.UUID
    decision: Literal["confirm", "cancel"]
    operation_type: Literal["create_order", "cancel_order", "initiate_return", "create_ticket"] | None = None
    target_resource_id: uuid.UUID | None = None
    parameters: dict[str, Any] | None = None


class ChatMessageIn(BaseModel):
    """HTTP body of one chat send.

    The conversation is identified by the URL path, so the body can
    never disagree with it. ``client_message_id`` is the browser's
    idempotency key.
    """

    model_config = ConfigDict(extra="forbid")

    client_message_id: uuid.UUID
    message: str
    product_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    confirmation: ConfirmationActionIn | None = None

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        return validate_rag_query(value)


class ChatIn(BaseModel):
    """Internal validated chat send (path conversation + body fields)."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: uuid.UUID
    client_message_id: uuid.UUID
    message: str
    product_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    confirmation: ConfirmationActionIn | None = None

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        return validate_rag_query(value)


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # strict=True rejects booleans and strings; the validator then
    # restricts the integer to the two documented values.
    rating: int = Field(strict=True)

    @field_validator("rating")
    @classmethod
    def validate_rating(cls, value: int) -> int:
        if value not in (-1, 1):
            raise ValueError("Rating must be -1 or 1")
        return value


class FeedbackOut(BaseModel):
    message_id: uuid.UUID
    rating: FeedbackRating


class ConfirmationCardOut(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    user_message_id: uuid.UUID
    response_message_id: uuid.UUID | None = None
    operation_type: Literal["create_order", "cancel_order", "initiate_return", "create_ticket"]
    target_resource_id: uuid.UUID | None = None
    status: Literal["pending", "confirmed", "cancelled", "expired", "superseded", "executed", "failed"]
    expires_at: datetime
    consumed_at: datetime | None = None
    created_at: datetime
    db_now: datetime
    parameters: dict[str, Any]
    display_details: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    outcome: str | None = None


class ConfirmationListOut(BaseModel):
    items: list[ConfirmationCardOut]
