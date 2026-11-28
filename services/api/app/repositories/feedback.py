"""Phase 7 feedback persistence (one effective rating per message)."""

import uuid

from psycopg import AsyncCursor


async def get_message_role_for_owner(
    cursor: AsyncCursor,
    *,
    message_id: uuid.UUID,
    user_id: uuid.UUID,
) -> str | None:
    """Return the message role only when the customer owns it.

    The join through ``conversations`` is the ownership check; a foreign
    or unknown message is indistinguishable to the caller.
    """

    await cursor.execute(
        """
        SELECT m.role
        FROM public.messages m
        JOIN public.conversations c ON c.id = m.conversation_id
        WHERE m.id = %s AND c.user_id = %s
        """,
        [message_id, user_id],
    )

    row = await cursor.fetchone()

    if row is None:
        return None

    return row[0]


async def upsert_feedback(
    cursor: AsyncCursor,
    *,
    message_id: uuid.UUID,
    rating: int,
) -> dict:
    """Insert or replace the single rating for a message."""

    await cursor.execute(
        """
        INSERT INTO public.feedback (message_id, rating)
        VALUES (%s, %s)
        ON CONFLICT (message_id)
        DO UPDATE SET rating = EXCLUDED.rating
        RETURNING message_id, rating
        """,
        [message_id, rating],
    )

    row = await cursor.fetchone()

    if row is None:  # pragma: no cover - RETURNING always yields a row
        raise RuntimeError("feedback upsert returned no row")

    return {"message_id": row[0], "rating": row[1]}
