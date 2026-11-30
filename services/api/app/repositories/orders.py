import uuid

from psycopg import AsyncCursor


_ORDER_COLUMNS = """
    id,
    customer_id,
    status,
    total,
    created_at
"""

# `oi.price` is the historical purchase price. `p.name`/`p.sku` are the
# current product attributes: no product snapshot is stored, so a later
# product rename is reflected here while the paid price is not.
_ORDER_ITEM_COLUMNS = """
    oi.id,
    oi.product_id,
    p.name AS product_name,
    p.sku AS product_sku,
    oi.quantity,
    oi.price,
    oi.price * oi.quantity AS line_total
"""


async def list_orders(
    cursor: AsyncCursor,
    *,
    limit: int,
    offset: int,
    customer_id: uuid.UUID | None, 
) -> tuple[list[dict], int]:
    
    params: list = []
    where_sql = ""

    # A customer_id means customer-scoped access.
    # None means all orders, decided by the service layer.
    if customer_id is not None:
        where_sql = "WHERE customer_id = %s"
        params.append(customer_id)

    # Count the orders in the permitted scope.
    count_sql = f"""
        SELECT count(*)
        FROM public.orders
        {where_sql}
    """

    await cursor.execute(count_sql, params)
    row = await cursor.fetchone()
    total = row[0] if row else 0

    # Fetch the requested page.
    page_sql = f"""
        SELECT {_ORDER_COLUMNS}
        FROM public.orders
        {where_sql}
        ORDER BY created_at DESC, id
        LIMIT %s OFFSET %s
    """

    page_params = params + [limit, offset]

    await cursor.execute(page_sql, page_params)
    rows = await cursor.fetchall()

    column_names = [column.name for column in cursor.description]

    items = [
        dict(zip(column_names, row, strict=True))
        for row in rows
    ]

    return items, total


async def get_order(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID | None = None,
) -> dict | None:
    """
    Fetch a single order by ID with optional customer_id filtering.
    
    If customer_id is provided, the order must belong to that customer.
    If customer_id is None, any order matching the ID is returned (admin).
    """
    params: list = [order_id]
    where_sql = "WHERE id = %s"

    if customer_id is not None:
        where_sql += " AND customer_id = %s"
        params.append(customer_id)

    sql = f"""
        SELECT {_ORDER_COLUMNS}
        FROM public.orders
        {where_sql}
    """

    await cursor.execute(sql, params)
    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]
    return dict(zip(column_names, row, strict=True))


async def list_order_items(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    limit: int | None = None,
) -> list[dict]:
    """Return one order's line items in deterministic order.

    Callers MUST authorize the order before calling this: the query is
    scoped by order id only, which is the identity the ownership check
    already approved. One statement for the whole page of items; the
    number of item rows never changes the number of queries.

    `price` is the historical purchase price from order_items, not the
    current products.price. `product_name` and `product_sku` are read
    from the current products row; products cannot disappear because the
    foreign key is ON DELETE RESTRICT.
    """

    columns = _ORDER_ITEM_COLUMNS
    pagination = ""
    params = [order_id]
    if limit is not None:
        columns = columns.replace("p.name", "left(p.name, 201)").replace("p.sku", "left(p.sku, 81)")
        pagination = "LIMIT %s"
        params.append(limit)
    await cursor.execute(
        f"""
        SELECT {columns}
        FROM public.order_items oi
        JOIN public.products p ON p.id = oi.product_id
        WHERE oi.order_id = %s
        ORDER BY oi.created_at, oi.id
        {pagination}
        """,
        params,
    )

    rows = await cursor.fetchall()
    column_names = [column.name for column in cursor.description]

    return [
        dict(zip(column_names, row, strict=True))
        for row in rows
    ]


async def list_customer_page(cursor: AsyncCursor, *, customer_id: uuid.UUID,
                             status: str | None, limit: int, offset: int) -> list[dict]:
    await cursor.execute(
        """
        SELECT id, status, total, created_at FROM public.orders
        WHERE customer_id = %s AND (%s::public.order_status IS NULL OR status = %s)
        ORDER BY created_at DESC, id ASC LIMIT %s OFFSET %s
        """,
        (customer_id, status, status, limit, offset),
    )
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]
