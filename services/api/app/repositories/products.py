import uuid
from decimal import Decimal

from psycopg import AsyncCursor
from psycopg.rows import dict_row

_PRODUCT_COLUMNS = """
    id,
    sku,
    name,
    description,
    price,
    currency,
    stock,
    category,
    created_at,
    updated_at
"""


async def list_products(
    cursor: AsyncCursor,
    *,
    limit: int,
    offset: int,
    category: str | None,
) -> tuple[list[dict], int]:
    
    params: list = []
    where_clauses: list[str] = []

    if category is not None:
        where_clauses.append("category = %s")
        params.append(category)

    where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    count_sql = f"SELECT count(*) FROM public.products{where_sql}"
    await cursor.execute(count_sql, params)
    row = await cursor.fetchone()
    total = row[0] if row else 0

    page_sql = f""" 
        SELECT {_PRODUCT_COLUMNS}
        FROM public.products{where_sql}
        ORDER BY created_at DESC, id
        LIMIT %s OFFSET %s
    """
    page_params = params + [limit, offset]
    await cursor.execute(page_sql, page_params)

    rows = await cursor.fetchall()

    column_names = [desc.name for desc in cursor.description]
    items = [dict(zip(column_names, row, strict=True)) for row in rows]

    return items, total


async def get_product_by_id(
    cursor: AsyncCursor,
    *,
    product_id,
) -> dict | None:
    sql = f"""
        SELECT {_PRODUCT_COLUMNS}
        FROM public.products
        WHERE id = %s
    """
    await cursor.execute(sql, [product_id])
    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [desc.name for desc in cursor.description]
    return dict(zip(column_names, row, strict=True))


async def search_catalog(cursor: AsyncCursor, *, query: str | None, category: str | None,
                         minimum: Decimal | None, maximum: Decimal | None,
                         lower_inclusive: bool, upper_inclusive: bool,
                         limit: int, offset: int, product_id: uuid.UUID | None = None,
                         exact_sku: bool = False, prefer_sku: bool = False, count_only: bool = False) -> list[dict]:
    lower_operator = ">=" if lower_inclusive else ">"
    upper_operator = "<=" if upper_inclusive else "<"
    projection = "count(*) AS total" if count_only else (
        "id, left(sku, 81) AS sku, left(name, 201) AS name, price, currency, stock, left(category, 81) AS category"
    )
    page = "" if count_only else "ORDER BY created_at DESC, id ASC LIMIT %(limit)s OFFSET %(offset)s"
    cursor.row_factory = dict_row
    await cursor.execute(
        f"""
        SELECT {projection}
        FROM public.products
        WHERE (%(product_id)s::uuid IS NULL OR id = %(product_id)s)
          AND CASE
                WHEN %(exact_sku)s OR (%(prefer_sku)s AND EXISTS (
                    SELECT 1 FROM public.products WHERE lower(sku) = lower(%(query)s)
                ))
                    THEN lower(sku) = lower(%(query)s)
                ELSE %(query)s::text IS NULL OR strpos(lower(name), lower(%(query)s)) > 0
                     OR strpos(lower(sku), lower(%(query)s)) > 0
              END
          AND (%(category)s::text IS NULL OR category = %(category)s)
          AND (%(minimum)s::numeric IS NULL OR price {lower_operator} %(minimum)s)
          AND (%(maximum)s::numeric IS NULL OR price {upper_operator} %(maximum)s)
        {page}
        """,
        dict(query=query, category=category, minimum=minimum, maximum=maximum, limit=limit, offset=offset,
             product_id=product_id, exact_sku=exact_sku, prefer_sku=prefer_sku),
    )
    return await cursor.fetchall()


async def lock_products_for_update(
    cursor: AsyncCursor,
    *,
    product_ids: list[uuid.UUID],
) -> dict[uuid.UUID, dict]:
    """Lock products in deterministic UUID order to prevent deadlocks and overselling."""
    if not product_ids:
        return {}
    sorted_ids = sorted(set(product_ids))
    await cursor.execute(
        """
        SELECT id, sku, name, price, currency, stock
        FROM public.products
        WHERE id = ANY(%s)
        ORDER BY id ASC
        FOR UPDATE
        """,
        [sorted_ids],
    )
    rows = await cursor.fetchall()
    columns = [desc.name for desc in cursor.description]
    result: dict[uuid.UUID, dict] = {}
    for row in rows:
        item = dict(zip(columns, row, strict=True))
        result[item["id"]] = item
    return result


async def deduct_product_stock(
    cursor: AsyncCursor,
    *,
    product_id: uuid.UUID,
    quantity: int,
) -> int | None:
    await cursor.execute(
        """
        UPDATE public.products
        SET stock = stock - %s, updated_at = now()
        WHERE id = %s AND stock >= %s
        RETURNING stock
        """,
        [quantity, product_id, quantity],
    )
    row = await cursor.fetchone()
    return row[0] if row is not None else None
