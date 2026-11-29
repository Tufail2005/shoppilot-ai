"""Private thread registry and retention for the pinned PostgreSQL saver."""

from psycopg import AsyncCursor
from psycopg_pool import AsyncConnectionPool


async def owned_thread(cursor: AsyncCursor, *, conversation_id, customer_id) -> str | None:
    params = (conversation_id, customer_id)
    await cursor.execute(
        """
        INSERT INTO shoppilot_checkpoint.threads (conversation_id)
        SELECT c.id FROM public.conversations c
        WHERE c.id = %s AND c.user_id = %s
        ON CONFLICT (conversation_id) DO NOTHING
        """,
        params,
    )
    await cursor.execute(
        """
        SELECT t.thread_id FROM shoppilot_checkpoint.threads t
        JOIN public.conversations c ON c.id = t.conversation_id
        WHERE c.id = %s AND c.user_id = %s
        """,
        params,
    )
    row = await cursor.fetchone()
    return row[0] if row else None


async def compact(pool: AsyncConnectionPool, thread_id: str, *, schema_version: int) -> bool:
    """Keep the root head and its dependencies. Caller holds the conversation lease."""
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cursor:
        await cursor.execute(
            """
            SELECT checkpoint_id, checkpoint
            FROM shoppilot_checkpoint.checkpoints
            WHERE thread_id = %s AND checkpoint_ns = ''
            ORDER BY checkpoint_id DESC LIMIT 1
            """,
            (thread_id,),
        )
        head = await cursor.fetchone()
        reset = False
        keep = None
        if head:
            values = head["checkpoint"]
            channels = values.get("channel_values") if isinstance(values, dict) else None
            # Phase 9 writes only v4, with a primitive application state and no
            # subgraphs or delta channels. Older formats may need parent writes.
            if (
                isinstance(channels, dict)
                and values.get("v") == 4
                and isinstance(values.get("channel_versions"), dict)
                and channels.get("schema_version", schema_version) == schema_version
            ):
                keep = head["checkpoint_id"]
            else:
                reset = True

        await cursor.execute(
            """
            DELETE FROM shoppilot_checkpoint.checkpoint_writes
            WHERE thread_id = %s
              AND (checkpoint_ns <> '' OR checkpoint_id IS DISTINCT FROM %s)
            """,
            (thread_id, keep),
        )
        await cursor.execute(
            """
            DELETE FROM shoppilot_checkpoint.checkpoint_blobs b
            WHERE b.thread_id = %s
              AND NOT EXISTS (
                SELECT 1 FROM shoppilot_checkpoint.checkpoints c
                WHERE c.thread_id = b.thread_id AND c.checkpoint_ns = b.checkpoint_ns
                  AND c.checkpoint_ns = '' AND c.checkpoint_id = %s
                  AND c.checkpoint -> 'channel_versions' ->> b.channel = b.version
              )
            """,
            (thread_id, keep),
        )
        await cursor.execute(
            """
            DELETE FROM shoppilot_checkpoint.checkpoints
            WHERE thread_id = %s
              AND (checkpoint_ns <> '' OR checkpoint_id IS DISTINCT FROM %s)
            """,
            (thread_id, keep),
        )
        await cursor.execute(
            """
            UPDATE shoppilot_checkpoint.checkpoints SET parent_checkpoint_id = NULL
            WHERE thread_id = %s AND checkpoint_ns = '' AND checkpoint_id = %s
              AND parent_checkpoint_id IS NOT NULL
            """,
            (thread_id, keep),
        )
        return reset
