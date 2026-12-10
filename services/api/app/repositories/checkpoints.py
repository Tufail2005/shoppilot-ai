"""Private thread registry and retention for the pinned PostgreSQL saver."""

from psycopg import AsyncCursor
from psycopg_pool import AsyncConnectionPool


GRAPH_VERSION_KEY = "shoppilot_graph_version"
GRAPH_VERSION = 3
COMPATIBLE_GRAPH_VERSIONS = frozenset({2, 3})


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
            SELECT checkpoint_id, checkpoint, metadata
            FROM shoppilot_checkpoint.checkpoints
            WHERE thread_id = %s AND checkpoint_ns = ''
              AND metadata->>'context_pending' IS DISTINCT FROM 'true'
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
            # Chat writes only v4, with a primitive application state and no
            # subgraphs or delta channels. Older formats may need parent writes.
            compatible = (
                isinstance(channels, dict)
                and values.get("v") == 4
                and isinstance(values.get("channel_versions"), dict)
                and channels.get("schema_version", schema_version) == schema_version
            )
            if schema_version == GRAPH_VERSION:
                head_version = channels.get("schema_version") if isinstance(channels, dict) else None
                compatible = (
                    isinstance(channels, dict)
                    and values.get("v") == 4
                    and isinstance(values.get("channel_versions"), dict)
                    and isinstance(head["metadata"], dict)
                    and head_version in COMPATIBLE_GRAPH_VERSIONS
                    and head["metadata"].get(GRAPH_VERSION_KEY) == head_version
                    and channels.get("stage") == "validated"
                )
            if compatible:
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


async def publish_context(cursor, *, conversation_id, user_message_id, attempt_id) -> None:
    """Publish the exact validated attempt in the assistant message transaction."""
    await cursor.execute(
        """
        UPDATE shoppilot_checkpoint.checkpoints p
        SET metadata = p.metadata - 'context_pending'
        FROM shoppilot_checkpoint.threads t, public.messages u
        WHERE t.conversation_id = %s AND p.thread_id = t.thread_id AND p.checkpoint_ns = ''
          AND u.id = %s AND u.conversation_id = t.conversation_id AND u.role = 'user'
          AND p.checkpoint->'channel_values'->>'user_message_id' = u.id::text
          AND p.checkpoint->'channel_values'->>'attempt_id' = %s
          AND p.checkpoint->'channel_values'->>'stage' = 'validated'
          AND NOT EXISTS (
              SELECT 1 FROM public.messages newer
              JOIN public.messages reply ON reply.reply_to_message_id = newer.id
                AND reply.conversation_id = newer.conversation_id AND reply.role = 'assistant'
              WHERE newer.conversation_id = u.conversation_id AND newer.role = 'user'
                AND (coalesce(newer.memory_position, 0), newer.created_at, newer.id)
                    > (coalesce(u.memory_position, 0), u.created_at, u.id)
          )
        """,
        (conversation_id, user_message_id, str(attempt_id)),
    )


async def purge_v2_batch(conn) -> int:
    """Rollback maintenance only: the operator must drain all chat writers first."""
    async with conn.transaction(), conn.cursor() as cursor:
        await cursor.execute(
            """
            SELECT t.thread_id
            FROM shoppilot_checkpoint.threads t
            JOIN public.conversations c ON c.id = t.conversation_id
            WHERE EXISTS (
                SELECT 1 FROM shoppilot_checkpoint.checkpoints p
                WHERE p.thread_id = t.thread_id
                  AND p.metadata -> %s::text = to_jsonb(%s::int)
            )
            ORDER BY t.thread_id LIMIT 100
            """,
            (GRAPH_VERSION_KEY, GRAPH_VERSION),
        )
        threads = [row[0] for row in await cursor.fetchall()]
        await cursor.execute(
            "DELETE FROM shoppilot_checkpoint.checkpoint_writes WHERE thread_id = ANY(%s::text[])",
            (threads,),
        )
        await cursor.execute(
            "DELETE FROM shoppilot_checkpoint.checkpoint_blobs WHERE thread_id = ANY(%s::text[])",
            (threads,),
        )
        await cursor.execute(
            "DELETE FROM shoppilot_checkpoint.checkpoints WHERE thread_id = ANY(%s::text[])",
            (threads,),
        )
        return len(threads)
