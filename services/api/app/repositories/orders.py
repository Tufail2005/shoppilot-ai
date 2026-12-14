import uuid
from datetime import date
from decimal import Decimal

from psycopg import AsyncCursor


_ORDER_COLUMNS = """
    id,
    customer_id,
    status,
    total,
    currency,
    created_at,
    expires_at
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
    status: str | None = None,
    order_id: uuid.UUID | None = None,
    include_item_summary: bool = False,
) -> tuple[list[dict], int]:
    filters = [
        ("customer_id = %s", customer_id),
        ("status = %s", status),
        ("id = %s", order_id),
    ]
    predicates = [sql for sql, value in filters if value is not None]
    where_sql = "WHERE " + " AND ".join(predicates) if predicates else ""
    params = [value for _, value in filters if value is not None]
    # Item reads run only against the authorized, bounded page.
    summary_sql = """
        , jsonb_build_object(
            'line_count', (SELECT count(*) FROM public.order_items WHERE order_id = page.id),
            'first_product_name', (
                SELECT left(p.name, 200)
                FROM public.order_items oi JOIN public.products p ON p.id = oi.product_id
                WHERE oi.order_id = page.id
                ORDER BY oi.created_at, oi.id LIMIT 1
            )
        ) AS item_summary
    """ if include_item_summary else ""
    await cursor.execute(
        f"""
        WITH filtered AS NOT MATERIALIZED (
            SELECT {_ORDER_COLUMNS} FROM public.orders {where_sql}
        ), page AS MATERIALIZED (
            SELECT * FROM filtered ORDER BY created_at DESC, id LIMIT %s OFFSET %s
        )
        SELECT totals.total, page.* {summary_sql}
        FROM (SELECT count(*) AS total FROM filtered) totals
        LEFT JOIN page ON true
        ORDER BY page.created_at DESC, page.id
        """,
        [*params, limit, offset],
    )
    rows = await cursor.fetchall()

    columns = [column.name for column in cursor.description[1:]]
    return [dict(zip(columns, row[1:], strict=True)) for row in rows if row[1] is not None], rows[0][0]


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


async def expire_stale_pending_orders(
    cursor: AsyncCursor,
    *,
    limit: int = 100,
) -> int:
    await cursor.execute(
        "SELECT public.expire_stale_pending_orders(%s::integer)",
        [limit],
    )
    row = await cursor.fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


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


async def list_customer_page(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    status: str | None,
    limit: int,
    offset: int,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
) -> list[dict]:
    await cursor.execute(
        """
        SELECT id, status, total, currency, created_at FROM public.orders
        WHERE customer_id = %s
          AND (%s::public.order_status IS NULL OR status = %s)
          AND (%s::date IS NULL OR created_at >= (%s::date AT TIME ZONE 'UTC'))
          AND (%s::date IS NULL OR created_at < ((%s::date + 1) AT TIME ZONE 'UTC'))
        ORDER BY created_at DESC, id ASC LIMIT %s OFFSET %s
        """,
        (customer_id, status, status, date_from, date_from, date_to, date_to, limit, offset),
    )
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]


async def count_customer_orders(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    status: str | None,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
) -> int:
    await cursor.execute(
        """
        SELECT COUNT(*) FROM public.orders
        WHERE customer_id = %s
          AND (%s::public.order_status IS NULL OR status = %s)
          AND (%s::date IS NULL OR created_at >= (%s::date AT TIME ZONE 'UTC'))
          AND (%s::date IS NULL OR created_at < ((%s::date + 1) AT TIME ZONE 'UTC'))
        """,
        (customer_id, status, status, date_from, date_from, date_to, date_to),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row is not None else 0


async def find_orders_by_attributes(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    status: str | None = None,
    order_date: str | date | None = None,
    total: Decimal | str | None = None,
    currency: str | None = None,
    candidate_ids: tuple[uuid.UUID, ...] | None = None,
    limit: int = 5,
) -> list[dict]:
    total_dec = Decimal(str(total)).quantize(Decimal("0.01")) if total is not None else None
    id_list = list(candidate_ids) if candidate_ids else None
    await cursor.execute(
        """
        SELECT id, status, total, currency, created_at FROM public.orders
        WHERE customer_id = %s
          AND (%s::uuid[] IS NULL OR id = ANY(%s::uuid[]))
          AND (%s::public.order_status IS NULL OR status = %s)
          AND (%s::date IS NULL OR created_at >= (%s::date AT TIME ZONE 'UTC'))
          AND (%s::date IS NULL OR created_at < ((%s::date + 1) AT TIME ZONE 'UTC'))
          AND (%s::numeric IS NULL OR total = %s::numeric)
          AND (%s::text IS NULL OR currency = %s)
        ORDER BY created_at DESC, id ASC LIMIT %s
        """,
        (
            customer_id,
            id_list, id_list,
            status, status,
            order_date, order_date,
            order_date, order_date,
            total_dec, total_dec,
            currency, currency,
            limit,
        ),
    )
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]


async def get_order_by_creation_key(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    client_request_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_ORDER_COLUMNS}, creation_fingerprint
        FROM public.orders
        WHERE customer_id = %s AND client_request_id = %s
        """,
        [customer_id, client_request_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def insert_order(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    total: Decimal,
    currency: str = "INR",
    client_request_id: uuid.UUID | None,
    creation_fingerprint: bytes | None,
) -> dict | None:
    await cursor.execute(
        f"""
        INSERT INTO public.orders (
            customer_id,
            status,
            total,
            currency,
            expires_at,
            client_request_id,
            creation_fingerprint
        )
        VALUES (%s, 'pending', %s, %s, pg_catalog.now() + interval '30 minutes', %s, %s)
        ON CONFLICT (customer_id, client_request_id)
        WHERE client_request_id IS NOT NULL
        DO NOTHING
        RETURNING {_ORDER_COLUMNS}
        """,
        [customer_id, total, currency, client_request_id, creation_fingerprint],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def insert_order_items(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
    items: list[tuple[uuid.UUID, int, Decimal]],
) -> None:
    for product_id, quantity, price in items:
        await cursor.execute(
            """
            INSERT INTO public.order_items (order_id, product_id, quantity, price)
            VALUES (%s, %s, %s, %s)
            """,
            [order_id, product_id, quantity, price],
        )


async def admin_advance_order_status(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
    target_status: str,
) -> dict:
    await cursor.execute(
        f"""
        SELECT {_ORDER_COLUMNS}
        FROM public.admin_advance_order_status(%s::uuid, %s::uuid, %s::public.order_status)
        """,
        (actor_id, order_id, target_status),
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("admin_advance_order_status returned no row")
    column_names = [column.name for column in cursor.description]
    return dict(zip(column_names, row, strict=True))


async def expire_stale_pending_orders(
    cursor: AsyncCursor,
    *,
    limit: int = 100,
) -> int:
    await cursor.execute(
        "SELECT public.expire_stale_pending_orders(%s::integer)",
        [limit],
    )
    row = await cursor.fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


async def get_order_cancellation_summary(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        """
        SELECT reason, created_at
        FROM public.order_cancellations
        WHERE order_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        [order_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    columns = [column.name for column in cursor.description]
    return dict(zip(columns, row, strict=True))


async def list_order_returns(
    cursor: AsyncCursor,
    *,
    order_id: uuid.UUID,
) -> list[dict]:
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            customer_id,
            ticket_id,
            reason,
            status,
            inventory_disposition,
            restocked_at,
            created_at,
            updated_at
        FROM public.returns
        WHERE order_id = %s
        ORDER BY created_at DESC, id DESC
        """,
        [order_id],
    )
    rows = await cursor.fetchall()
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in rows]


async def list_order_refund_decision_summaries(
    cursor: AsyncCursor,
    *,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
) -> list[dict]:
    await cursor.execute(
        """
        SELECT
            id,
            order_id,
            source_type,
            currency,
            calculated_amount,
            reserved_amount,
            disposition,
            reason,
            settlement,
            settled_at,
            settlement_ref,
            escalation_id,
            decided_at
        FROM public.list_order_refund_decision_summaries(%s::uuid, %s::uuid)
        """,
        [actor_id, order_id],
    )
    rows = await cursor.fetchall()
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in rows]
