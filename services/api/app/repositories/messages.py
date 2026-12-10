"""Phase 7 message persistence (append-only).

The application role receives ``SELECT, INSERT`` only: no statement in
this module can rewrite or delete history.

Idempotency is database-enforced by two partial unique indexes, and the
``ON CONFLICT`` clauses name their exact conflict target so an unrelated
constraint violation (a foreign key, a check) is never swallowed.
"""

import uuid

from psycopg import AsyncCursor
from psycopg.types.json import Jsonb


_MESSAGE_COLUMNS = """
    id,
    conversation_id,
    role,
    content,
    citations,
    created_at,
    memory_position,
    client_message_id,
    reply_to_message_id,
    business_reference_kind,
    business_reference_ids
"""


async def insert_user_message(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    content: str,
    client_message_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        INSERT INTO public.messages
            (conversation_id, role, content, client_message_id)
        VALUES (%s, 'user', %s, %s)
        ON CONFLICT (conversation_id, client_message_id)
            WHERE client_message_id IS NOT NULL
            DO NOTHING
        RETURNING {_MESSAGE_COLUMNS}
        """,
        [conversation_id, content, client_message_id],
    )

    return await _fetch_optional(cursor)


async def insert_assistant_message(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    content: str,
    citations: list[dict],
    reply_to_message_id: uuid.UUID,
    business_reference_kind: str | None = None,
    business_reference_ids: tuple[uuid.UUID, ...] = (),
) -> dict | None:
    await cursor.execute(
        f"""
        INSERT INTO public.messages
            (conversation_id, role, content, citations, reply_to_message_id,
             business_reference_kind, business_reference_ids)
        VALUES (%s, 'assistant', %s, %s, %s, %s, %s)
        ON CONFLICT (reply_to_message_id)
            WHERE reply_to_message_id IS NOT NULL
            DO NOTHING
        RETURNING {_MESSAGE_COLUMNS}
        """,
        [
            conversation_id,
            content,
            Jsonb(citations),
            reply_to_message_id,
            business_reference_kind,
            list(business_reference_ids) if business_reference_ids else None,
        ],
    )

    return await _fetch_optional(cursor)


async def get_by_client_message_id(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    client_message_id: uuid.UUID,
) -> dict | None:
    await cursor.execute(
        f"""
        SELECT {_MESSAGE_COLUMNS}
        FROM public.messages
        WHERE conversation_id = %s
          AND client_message_id = %s
          AND role = 'user'
        """,
        [conversation_id, client_message_id],
    )

    return await _fetch_optional(cursor)


async def get_owned_message(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    message_id: uuid.UUID,
    user_id: uuid.UUID,
) -> dict | None:
    """Re-read one message through its owning conversation.

    Used by ambiguous-commit reconciliation: row existence alone is not
    proof of ownership, role or content.
    """

    await cursor.execute(
        """
        SELECT m.id, m.conversation_id, m.role, m.content, m.citations,
               m.created_at, m.memory_position, m.client_message_id, m.reply_to_message_id,
               f.rating AS feedback_rating
        FROM public.messages m
        JOIN public.conversations c ON c.id = m.conversation_id
        LEFT JOIN public.feedback f ON f.message_id = m.id
        WHERE m.id = %s
          AND m.conversation_id = %s
          AND c.user_id = %s
        """,
        [message_id, conversation_id, user_id],
    )

    return await _fetch_optional(cursor)


async def get_owned_reply(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    reply_to_message_id: uuid.UUID,
    user_id: uuid.UUID,
) -> dict | None:
    """Return the committed assistant reply when the customer owns it."""

    await cursor.execute(
        """
        SELECT m.id, m.conversation_id, m.role, m.content, m.citations,
               m.created_at, m.memory_position, m.client_message_id, m.reply_to_message_id,
               m.business_reference_kind, m.business_reference_ids,
               f.rating AS feedback_rating
        FROM public.messages m
        JOIN public.conversations c ON c.id = m.conversation_id
        LEFT JOIN public.feedback f ON f.message_id = m.id
        WHERE m.reply_to_message_id = %s
          AND m.conversation_id = %s
          AND m.role = 'assistant'
          AND c.user_id = %s
        """,
        [reply_to_message_id, conversation_id, user_id],
    )

    return await _fetch_optional(cursor)


async def list_messages(
    cursor: AsyncCursor,
    *,
    conversation_id: uuid.UUID,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    """Return user/assistant history and its total from one statement.

    ``offset`` counts from the newest message (``0`` is the latest page),
    so the frontend loads older history by increasing it. The page is
    selected newest-first with a deterministic ``(created_at, id)`` order
    and then returned oldest-first. The ``filtered`` CTE is evaluated
    once, so the page and the total share a snapshot.
    """

    await cursor.execute(
        f"""
        WITH filtered AS (
            SELECT m.id, m.role, m.content, m.citations, m.created_at,
                   m.client_message_id, m.reply_to_message_id,
                   f.rating AS feedback_rating
            FROM public.messages m
            LEFT JOIN public.feedback f ON f.message_id = m.id
            WHERE m.conversation_id = %s
              AND m.role IN ('user', 'assistant')
        ),
        total AS (SELECT count(*) AS total FROM filtered),
        page AS (
            SELECT * FROM filtered
            ORDER BY created_at DESC, id DESC
            LIMIT %s OFFSET %s
        )
        SELECT p.*, t.total
        FROM total t
        LEFT JOIN page p ON true
        ORDER BY p.created_at, p.id
        """,
        [conversation_id, limit, offset],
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


async def _fetch_optional(cursor: AsyncCursor) -> dict | None:
    row = await cursor.fetchone()

    if row is None:
        return None

    column_names = [column.name for column in cursor.description]
    return dict(zip(column_names, row, strict=True))
