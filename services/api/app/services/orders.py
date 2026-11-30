import uuid

from psycopg import AsyncCursor

from app.repositories import orders as orders_repository

from app.services import ownership

async def list_orders(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    limit: int,
    offset: int,
    customer_view: bool = False,
) -> tuple[list[dict], int]:
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view
    )

    return await orders_repository.list_orders(
        cursor,
        limit=limit,
        offset=offset,
        customer_id=customer_id,
    )


async def get_order(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    customer_view: bool = False,
    item_limit: int | None = None,
) -> dict:
    # Ownership or authorized admin access is enforced first and the
    # returned row is the authorized identity. The item query then uses
    # that identity, never the raw request value.
    order = await ownership.assert_can_access_order(
        cursor,
        user_id=user_id,
        order_id=order_id,
        customer_view=customer_view,
    )

    options = {"limit": item_limit} if item_limit is not None else {}
    order["items"] = await orders_repository.list_order_items(cursor, order_id=order["id"], **options)

    return order
