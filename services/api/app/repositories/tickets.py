import uuid

from psycopg import AsyncCursor


_TICKET_COLUMNS = """
    id,
    customer_id,
    order_id,
    subject,
    description,
    status,
    priority,
    assigned_to_type,
    assigned_admin_id,
    created_at,
    updated_at
"""


async def list_tickets(
    cursor: AsyncCursor,
    *,
    limit: int,
    offset: int,
    customer_id: uuid.UUID | None,
    status: str | None = None,
    priority: str | None = None,
    order_id: uuid.UUID | None = None,
) -> tuple[list[dict], int]:
    filters = [
        ("customer_id = %s", customer_id),
        ("status = %s", status),
        ("priority = %s", priority),
        ("order_id = %s", order_id),
    ]
    predicates = [sql for sql, value in filters if value is not None]
    where_sql = "WHERE " + " AND ".join(predicates) if predicates else ""
    params = [value for _, value in filters if value is not None]
    await cursor.execute(
        f"""
        WITH filtered AS NOT MATERIALIZED (
            SELECT {_TICKET_COLUMNS} FROM public.tickets {where_sql}
        ), page AS (
            SELECT * FROM filtered ORDER BY id LIMIT %s OFFSET %s
        )
        SELECT totals.total, page.*
        FROM (SELECT count(*) AS total FROM filtered) totals
        LEFT JOIN page ON true
        ORDER BY page.id
        """,
        [*params, limit, offset],
    )

    rows = await cursor.fetchall()
    columns = [column.name for column in cursor.description[1:]]
    return [dict(zip(columns, row[1:], strict=True)) for row in rows if row[1] is not None], rows[0][0]


async def get_ticket(
    cursor: AsyncCursor,
    *,
    ticket_id: uuid.UUID,
    customer_id: uuid.UUID | None = None,
    summary_only: bool = False,
) -> dict | None:
    params: list = [ticket_id]
    where_sql = "WHERE id = %s"

    if customer_id is not None:
        where_sql += " AND customer_id = %s"
        params.append(customer_id)

    await cursor.execute(
        f"""
        SELECT {_TICKET_SUMMARY if summary_only else _TICKET_COLUMNS}
        FROM public.tickets
        {where_sql}
        """,
        params,
    )

    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]

    return dict(zip(column_names, row, strict=True))


async def list_open_tickets_for_duplicate_check(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    order_id: uuid.UUID | None,
    lock: bool = False,
) -> list[dict]:
    order_clause = "order_id = %s" if order_id is not None else "order_id IS NULL"
    lock_clause = "FOR UPDATE" if lock else ""
    params: list = [customer_id]
    if order_id is not None:
        params.append(order_id)
    await cursor.execute(
        f"""
        SELECT {_TICKET_COLUMNS}
        FROM public.tickets
        WHERE customer_id = %s
          AND {order_clause}
          AND status NOT IN ('resolved', 'closed')
        ORDER BY created_at DESC, id DESC
        {lock_clause}
        """,
        params,
    )
    rows = await cursor.fetchall()
    column_names = [column.name for column in cursor.description]
    return [dict(zip(column_names, row, strict=True)) for row in rows]


_TICKET_SUMMARY = "id, left(subject, 201) AS subject, status, created_at, updated_at"


async def list_customer_page(cursor: AsyncCursor, *, customer_id: uuid.UUID,
                             status: str | None, limit: int, offset: int) -> list[dict]:
    await cursor.execute(
        f"""
        SELECT {_TICKET_SUMMARY} FROM public.tickets
        WHERE customer_id = %s AND (%s::public.ticket_status IS NULL OR status = %s)
        ORDER BY created_at DESC, id ASC LIMIT %s OFFSET %s
        """,
        (customer_id, status, status, limit, offset),
    )
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]


async def count_customer_tickets(cursor: AsyncCursor, *, customer_id: uuid.UUID, status: str | None) -> int:
    await cursor.execute(
        """
        SELECT COUNT(*) FROM public.tickets
        WHERE customer_id = %s AND (%s::public.ticket_status IS NULL OR status = %s)
        """,
        (customer_id, status, status),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row is not None else 0


async def get_ticket_for_update(
    cursor: AsyncCursor,
    *,
    ticket_id: uuid.UUID,
) -> dict | None:
    """Read a ticket and hold its row lock until the transaction ends.

    The service uses this to compare requested values against current
    state and to serialize concurrent mutations. The status transition
    matrix is still enforced by the database trigger.
    """

    await cursor.execute(
        f"""
        SELECT {_TICKET_COLUMNS}
        FROM public.tickets
        WHERE id = %s
        FOR UPDATE
        """,
        [ticket_id],
    )

    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]

    return dict(zip(column_names, row, strict=True))


async def list_open_tickets_for_duplicate_check(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    order_id: uuid.UUID | None,
    lock: bool = False,
) -> list[dict]:
    order_clause = "order_id = %s" if order_id is not None else "order_id IS NULL"
    lock_clause = "FOR UPDATE" if lock else ""
    params: list = [customer_id]
    if order_id is not None:
        params.append(order_id)
    await cursor.execute(
        f"""
        SELECT {_TICKET_COLUMNS}
        FROM public.tickets
        WHERE customer_id = %s
          AND {order_clause}
          AND status NOT IN ('resolved', 'closed')
        ORDER BY created_at DESC, id DESC
        {lock_clause}
        """,
        params,
    )
    rows = await cursor.fetchall()
    column_names = [column.name for column in cursor.description]
    return [dict(zip(column_names, row, strict=True)) for row in rows]


async def create_ticket(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    order_id: uuid.UUID | None,
    subject: str,
    description: str | None,
    client_request_id: uuid.UUID | None,
    creation_fingerprint: bytes | None,
) -> dict | None:
    await cursor.execute(
        f"""
        INSERT INTO public.tickets (
            customer_id,
            order_id,
            subject,
            description,
            status,
            priority,
            client_request_id,
            creation_fingerprint,
            ai_scheduling_required
        )
        VALUES (%s, %s, %s, %s, 'open', 'medium', %s, %s, true)
        ON CONFLICT (customer_id, client_request_id)
        WHERE client_request_id IS NOT NULL DO NOTHING
        RETURNING {_TICKET_COLUMNS}
        """,
        [customer_id, order_id, subject, description, client_request_id, creation_fingerprint],
    )

    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]

    return dict(zip(column_names, row, strict=True))


async def list_open_tickets_for_duplicate_check(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    order_id: uuid.UUID | None,
    lock: bool = False,
) -> list[dict]:
    order_clause = "order_id = %s" if order_id is not None else "order_id IS NULL"
    lock_clause = "FOR UPDATE" if lock else ""
    params: list = [customer_id]
    if order_id is not None:
        params.append(order_id)
    await cursor.execute(
        f"""
        SELECT {_TICKET_COLUMNS}
        FROM public.tickets
        WHERE customer_id = %s
          AND {order_clause}
          AND status NOT IN ('resolved', 'closed')
        ORDER BY created_at DESC, id DESC
        {lock_clause}
        """,
        params,
    )
    rows = await cursor.fetchall()
    column_names = [column.name for column in cursor.description]
    return [dict(zip(column_names, row, strict=True)) for row in rows]


async def get_creation_attempt(
    cursor: AsyncCursor, *, customer_id: uuid.UUID, client_request_id: uuid.UUID
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_TICKET_COLUMNS}, creation_fingerprint
        FROM public.tickets
        WHERE customer_id = %s AND client_request_id = %s
        """,
        [customer_id, client_request_id],
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return dict(zip((column.name for column in cursor.description), row, strict=True))


async def update_ticket(
    cursor: AsyncCursor,
    *,
    ticket_id: uuid.UUID,
    updates: dict,
) -> dict | None:
    # Never use client-supplied keys as SQL column names.
    allowed_columns = {
        "status": "status",
        "priority": "priority",
    }

    if not updates:
        raise ValueError("At least one update field is required")

    set_clauses: list[str] = []
    params: list = []

    for field, value in updates.items():
        column = allowed_columns.get(field)

        if column is None:
            raise ValueError(f"Unsupported ticket field: {field}")

        set_clauses.append(f"{column} = %s")
        params.append(value)

    params.append(ticket_id)

    await cursor.execute(
        f"""
        UPDATE public.tickets
        SET {", ".join(set_clauses)}
        WHERE id = %s
        RETURNING {_TICKET_COLUMNS}
        """,
        params,
    )

    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]

    return dict(zip(column_names, row, strict=True))


async def list_open_tickets_for_duplicate_check(
    cursor: AsyncCursor,
    *,
    customer_id: uuid.UUID,
    order_id: uuid.UUID | None,
    lock: bool = False,
) -> list[dict]:
    order_clause = "order_id = %s" if order_id is not None else "order_id IS NULL"
    lock_clause = "FOR UPDATE" if lock else ""
    params: list = [customer_id]
    if order_id is not None:
        params.append(order_id)
    await cursor.execute(
        f"""
        SELECT {_TICKET_COLUMNS}
        FROM public.tickets
        WHERE customer_id = %s
          AND {order_clause}
          AND status NOT IN ('resolved', 'closed')
        ORDER BY created_at DESC, id DESC
        {lock_clause}
        """,
        params,
    )
    rows = await cursor.fetchall()
    column_names = [column.name for column in cursor.description]
    return [dict(zip(column_names, row, strict=True)) for row in rows]
