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
    status: str | None = None,
    order_id: uuid.UUID | None = None,
    include_item_summary: bool = False,
    include_customer_label: bool = False,
) -> tuple[list[dict], int]:
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view, include_customer_label=include_customer_label
    )

    items, total = await orders_repository.list_orders(
        cursor,
        limit=limit,
        offset=offset,
        customer_id=customer_id,
        status=status,
        order_id=order_id,
        include_item_summary=include_item_summary,
    )
    if include_customer_label:
        await ownership.attach_commerce_customer_labels(cursor, user_id=user_id, resource="order", rows=items)
    return items, total


async def get_order(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    order_id: uuid.UUID,
    customer_view: bool = False,
    item_limit: int | None = None,
    include_customer_label: bool = False,
) -> dict:
    # Ownership or authorized admin access is enforced first and the
    # returned row is the authorized identity. The item query then uses
    # that identity, never the raw request value.
    customer_id = await ownership.commerce_owner(
        cursor, user_id=user_id, customer_view=customer_view, include_customer_label=include_customer_label
    )
    order = await ownership.require_order(cursor, order_id=order_id, customer_id=customer_id)

    options = {"limit": item_limit} if item_limit is not None else {}
    order["items"] = await orders_repository.list_order_items(cursor, order_id=order["id"], **options)
    if include_customer_label:
        await ownership.attach_commerce_customer_labels(cursor, user_id=user_id, resource="order", rows=[order])

    return order
