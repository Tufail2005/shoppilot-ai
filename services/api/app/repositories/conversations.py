"""Phase 7 conversation persistence.

Every statement filters by the server-derived ``user_id``. The backend
role has ``BYPASSRLS``, so these predicates are the authorization
boundary, not the Phase 3.10 policies.
"""

import uuid

from psycopg import AsyncCursor


_CONVERSATION_COLUMNS = """
    id,
    title,
    created_at,
    updated_at
"""


async def create_if_absent(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
    title: str,
) -> None:
    """Insert a new conversation without ever taking over an existing id.

    The conflict target is the primary key only, so an unrelated
    constraint violation is never silently ignored.
    """

    await cursor.execute(
        """
        INSERT INTO public.conversations (id, user_id, title)
        VALUES (%s, %s, %s)
        ON CONFLICT (id) DO NOTHING
        """,
        [conversation_id, user_id, title],
    )


async def get_conversation(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_CONVERSATION_COLUMNS}
        FROM public.conversations
        WHERE id = %s AND user_id = %s
        """,
        [conversation_id, user_id],
    )

    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]
    return dict(zip(column_names, row, strict=True))


async def list_conversations(
    cursor: AsyncCursor,
    *,
    user_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    """Return one page and the total from a single statement.

    The ``filtered`` CTE is evaluated once, so the page and the total
    cannot disagree under concurrent writes.
    """

    await cursor.execute(
        f"""
        WITH filtered AS (
            SELECT {_CONVERSATION_COLUMNS}
            FROM public.conversations
            WHERE user_id = %s
        ),
        total AS (SELECT count(*) AS total FROM filtered),
        page AS (
            SELECT * FROM filtered
            ORDER BY updated_at DESC, id DESC
            LIMIT %s OFFSET %s
        )
        SELECT p.*, t.total
        FROM total t
        LEFT JOIN page p ON true
        ORDER BY p.updated_at DESC, p.id DESC
        """,
        [user_id, limit, offset],
    )

    rows = await cursor.fetchall()
    column_names = [column.name for column in cursor.description]

    items: list[dict] = []
    total = 0

    for row in rows:
        record = dict(zip(column_names, row, strict=True))
        total = record.pop("total")
        if record["id"] is not None:
            items.append(record)

    return items, total


async def touch(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
) -> int:
    """Bump recency; return the affected row count (0 means not owned)."""

    await cursor.execute(
        """
        UPDATE public.conversations
        SET updated_at = now()
        WHERE id = %s AND user_id = %s
        """,
        [conversation_id, user_id],
    )

    return cursor.rowcount
