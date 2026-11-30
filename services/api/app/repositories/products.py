from decimal import Decimal

from psycopg import AsyncCursor
from psycopg.rows import dict_row

_PRODUCT_COLUMNS = """
    id,
    sku,
    name,
    description,
    price,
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
                         limit: int, offset: int) -> list[dict]:
    lower_operator = ">=" if lower_inclusive else ">"
    upper_operator = "<=" if upper_inclusive else "<"
    cursor.row_factory = dict_row
    await cursor.execute(
        f"""
        SELECT id, left(sku, 81) AS sku, left(name, 201) AS name, price, stock,
               left(category, 81) AS category
        FROM public.products
        WHERE (%(query)s::text IS NULL OR strpos(lower(name), lower(%(query)s)) > 0
               OR strpos(lower(sku), lower(%(query)s)) > 0)
          AND (%(category)s::text IS NULL OR category = %(category)s)
          AND (%(minimum)s::numeric IS NULL OR price {lower_operator} %(minimum)s)
          AND (%(maximum)s::numeric IS NULL OR price {upper_operator} %(maximum)s)
        ORDER BY created_at DESC, id ASC
        LIMIT %(limit)s OFFSET %(offset)s
        """,
        dict(query=query, category=category, minimum=minimum, maximum=maximum, limit=limit, offset=offset),
    )
    return await cursor.fetchall()
