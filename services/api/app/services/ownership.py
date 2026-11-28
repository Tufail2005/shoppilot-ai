# centralizes order access checks so both the order-detail endpoint and ticket creation use the same authorization rules.

import uuid

from fastapi import HTTPException, status
from psycopg import AsyncCursor

from app.repositories import conversations as conversations_repository
from app.repositories import orders as orders_repository
from app.repositories import profiles as profiles_repository


async def commerce_owner(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    customer_view: bool,
) -> uuid.UUID | None:
    role = await profiles_repository.get_profile_role(
        cursor,
        user_id=str(user_id),
    )

    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User profile not found",
        )

    if role == "customer":
        return user_id
    if role == "admin" and not customer_view:
        return None
    raise HTTPException(403, "Insufficient permissions")


async def assert_can_access_order(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    customer_view: bool = False,
) -> dict:
    customer_id = await commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view
    )
    return await require_order(cursor, order_id=order_id, customer_id=customer_id)


async def require_order(
    cursor: AsyncCursor, *, order_id: uuid.UUID, customer_id: uuid.UUID | None
) -> dict:
    order = await orders_repository.get_order(
        cursor,
        order_id=order_id,
        customer_id=customer_id,
    )

    if order is None:
        # Avoid revealing whether another customer's order exists.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    return order


async def assert_can_access_conversation(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> dict:
    """Return the conversation when the authenticated customer owns it.

    Phase 7 has no administrator branch: a conversation is only ever
    visible to its ``user_id``. A foreign and an unknown conversation
    both raise the same 404 so existence is never disclosed.
    """

    conversation = await conversations_repository.get_conversation(
        cursor,
        conversation_id=conversation_id,
        user_id=user_id,
    )

    if conversation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )

    return conversation
