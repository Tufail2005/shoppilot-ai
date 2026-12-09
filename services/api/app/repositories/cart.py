import uuid

from psycopg import AsyncCursor


_CART_ITEM_COLUMNS = """
    ci.id,
    ci.product_id,
    p.sku AS product_sku,
    p.name AS product_name,
    p.price AS unit_price,
    p.currency AS currency,
    ci.quantity,
    p.stock AS available_stock,
    p.price * ci.quantity AS subtotal,
    ci.created_at,
    ci.updated_at
"""


async def list_cart_items(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
) -> list[dict]:
    await cursor.execute(
        f"""
        SELECT {_CART_ITEM_COLUMNS}
        FROM public.cart_items ci
        JOIN public.products p ON p.id = ci.product_id
        WHERE ci.customer_id = %s
        ORDER BY ci.created_at ASC, ci.id ASC
        """,
        [customer_id],
    )
    rows = await cursor.fetchall()
    columns = [desc.name for desc in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in rows]


async def get_cart_item(
    cursor: AsyncCursor,
    *,
    item_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_CART_ITEM_COLUMNS}
        FROM public.cart_items ci
        JOIN public.products p ON p.id = ci.product_id
        WHERE ci.id = %s AND ci.customer_id = %s
        """,
        [item_id, customer_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [desc.name for desc in cursor.description]
    return dict(zip(columns, row, strict=True))


async def get_cart_item_by_product(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    product_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        """
        SELECT id, customer_id, product_id, quantity, created_at, updated_at
        FROM public.cart_items
        WHERE customer_id = %s AND product_id = %s
        FOR UPDATE
        """,
        [customer_id, product_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [desc.name for desc in cursor.description]
    return dict(zip(columns, row, strict=True))


async def insert_cart_item(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    product_id: uuid.UUID,
    quantity: int,
) -> uuid.UUID:
    await cursor.execute(
        """
        INSERT INTO public.cart_items (customer_id, product_id, quantity)
        VALUES (%s, %s, %s)
        RETURNING id
        """,
        [customer_id, product_id, quantity],
    )
    row = await cursor.fetchone()
    return row[0]


async def update_cart_item_quantity(
    cursor: AsyncCursor,
    *,
    item_id: uuid.UUID,
    customer_id: uuid.UUID,
    quantity: int,
) -> uuid.UUID | None:
    await cursor.execute(
        """
        UPDATE public.cart_items
        SET quantity = %s, updated_at = now()
        WHERE id = %s AND customer_id = %s
        RETURNING id
        """,
        [quantity, item_id, customer_id],
    )
    row = await cursor.fetchone()
    return row[0] if row is not None else None


async def delete_cart_item(
    cursor: AsyncCursor,
    *,
    item_id: uuid.UUID,
    customer_id: uuid.UUID,
) -> bool:
    await cursor.execute(
        """
        DELETE FROM public.cart_items
        WHERE id = %s AND customer_id = %s
        RETURNING id
        """,
        [item_id, customer_id],
    )
    return await cursor.fetchone() is not None


async def delete_cart_items_by_products(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    product_ids: list[uuid.UUID],
) -> None:
    if not product_ids:
        return
    await cursor.execute(
        """
        DELETE FROM public.cart_items
        WHERE customer_id = %s AND product_id = ANY(%s)
        """,
        [customer_id, product_ids],
    )
