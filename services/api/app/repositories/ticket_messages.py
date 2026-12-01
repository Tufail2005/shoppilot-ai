"""Ticket message persistence.

Messages are a separate persistence responsibility from the Phase 7
chat tables (``public.conversations`` / ``public.messages``).

This module is read-only by design: no message writer exists in Phase
6.9, so ``shoppilot_api`` holds SELECT only. A future writer must derive
``sender_type`` from the authenticated role (or the trusted AI context)
and ``sender_id`` from the authenticated subject — never from a request
body — and re-check ticket ownership before inserting.
"""

import uuid

from psycopg import AsyncCursor


_MESSAGE_COLUMNS = """
    id,
    ticket_id,
    sender_type,
    sender_id,
    content,
    is_internal,
    created_at,
    citations
"""


async def list_messages(
    cursor: AsyncCursor,
    *,
    ticket_id: uuid.UUID,
    include_internal: bool,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    where_sql = "WHERE ticket_id = %s"
    params: list = [ticket_id]

    # A customer's view and its pagination total must agree, so the
    # visibility predicate is part of both statements.
    if not include_internal:
        where_sql += " AND is_internal = false"

    await cursor.execute(
        f"""
        SELECT count(*)
        FROM public.ticket_messages
        {where_sql}
        """,
        params,
    )

    row = await cursor.fetchone()
    total = row[0] if row else 0

    await cursor.execute(
        f"""
        SELECT {_MESSAGE_COLUMNS}
        FROM public.ticket_messages
        {where_sql}
        ORDER BY created_at, id
        LIMIT %s OFFSET %s
        """,
        params + [limit, offset],
    )

    rows = await cursor.fetchall()
    column_names = [column.name for column in cursor.description]

    items = [
        dict(zip(column_names, row, strict=True))
        for row in rows
    ]

    return items, total


async def visible_excerpts(cursor: AsyncCursor, *, ticket_id: uuid.UUID, limit: int) -> list[dict]:
    await cursor.execute(
        """
        SELECT id, sender_type, left(content, 401) AS excerpt, created_at
        FROM public.ticket_messages
        WHERE ticket_id = %s AND NOT is_internal
        ORDER BY created_at, id LIMIT %s
        """,
        (ticket_id, limit),
    )
    columns = [column.name for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in await cursor.fetchall()]
