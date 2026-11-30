"""Owner-scoped keyset reads of completed turns and summary compare-and-set."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg.rows import tuple_row


type MemoryKey = tuple[int, datetime, UUID]


@dataclass(frozen=True, slots=True)
class CompletedTurn:
    key: MemoryKey
    question_key: MemoryKey
    question: str


@dataclass(frozen=True, slots=True)
class SummaryRow:
    text: str | None
    message_id: UUID | None
    key: MemoryKey | None


_ASSISTANT_KEY = "(coalesce(a.memory_position, 0), a.created_at, a.id)"
_USER_KEY = "(coalesce(u.memory_position, 0), u.created_at, u.id)"
_CUTOFF = "ROW(%(cutoff_position)s::bigint, %(cutoff_time)s::timestamptz, %(cutoff_id)s::uuid)"
_BEFORE = "ROW(%(before_position)s::bigint, %(before_time)s::timestamptz, %(before_id)s::uuid)"
_AFTER = "ROW(%(after_position)s::bigint, %(after_time)s::timestamptz, %(after_id)s::uuid)"
_ELIGIBLE = """
    FROM public.messages a
    JOIN public.messages u ON u.id = a.reply_to_message_id AND u.conversation_id = a.conversation_id
    JOIN public.conversations c ON c.id = a.conversation_id AND c.user_id = %(customer)s
    WHERE a.conversation_id = %(conversation)s AND a.role = 'assistant'
      AND a.reply_to_message_id IS NOT NULL AND u.role = 'user'
      AND btrim(a.content) <> '' AND btrim(u.content) <> ''
"""


def message_key(row: dict) -> MemoryKey:
    return row.get("memory_position") or 0, row["created_at"], row["id"]


def _key_parameters(prefix: str, key: MemoryKey) -> dict:
    return dict(zip((f"{prefix}_position", f"{prefix}_time", f"{prefix}_id"), key, strict=True))


async def read_summary(cursor, scope: dict) -> SummaryRow:
    await cursor.execute(
        """
        SELECT summary, summary_through_message_id
        FROM public.conversations
        WHERE id = %(conversation)s AND user_id = %(customer)s
        """,
        scope,
    )
    row = await cursor.fetchone()
    if row is None:
        return SummaryRow(None, None, None)
    text, message_id = row
    if message_id is None:
        return SummaryRow(text, None, None)
    await cursor.execute(
        f"""
        SELECT coalesce(a.memory_position, 0), a.created_at, a.id
        {_ELIGIBLE} AND a.id = %(message)s
        """,
        scope | {"message": message_id},
    )
    return SummaryRow(text, message_id, await cursor.fetchone())


async def _turns(cursor, scope: dict, cutoff: MemoryKey, *, before: MemoryKey | None = None,
                 after: MemoryKey | None = None) -> list[CompletedTurn]:
    params = scope | _key_parameters("cutoff", cutoff)
    bounds = ""
    if before is not None:
        bounds = f"AND {_ASSISTANT_KEY} < {_BEFORE}"
        params.update(_key_parameters("before", before))
    if after is not None:
        bounds += f" AND {_ASSISTANT_KEY} > {_AFTER}"
        params.update(_key_parameters("after", after))
    order = "DESC" if before is None else "ASC"
    limit = 5 if before is None else 10
    await cursor.execute(
        f"""
        SELECT coalesce(a.memory_position, 0), a.created_at, a.id,
               coalesce(u.memory_position, 0), u.created_at, u.id, left(u.content, 768)
        {_ELIGIBLE}
          AND {_ASSISTANT_KEY} < {_CUTOFF} AND {_USER_KEY} < {_CUTOFF}
          {bounds}
        ORDER BY coalesce(a.memory_position, 0) {order}, a.created_at {order}, a.id {order}
        LIMIT {limit}
        """,
        params,
    )
    return [CompletedTurn((position, created_at, message_id), (user_position, user_time, user_id), question)
            for position, created_at, message_id, user_position, user_time, user_id, question
            in await cursor.fetchall()]


async def load(cursor, scope: dict, cutoff: MemoryKey, *, include_older: bool = True):
    turns = await _turns(cursor, scope, cutoff)
    recent = list(reversed(turns))
    if cutoff[0] == 0:
        # A legacy reply and its question can share a timestamp, with UUID
        # ties placing the reply first. Rebuild recent context only on a
        # legacy retry; a later summary may cover users beyond this cutoff.
        return SummaryRow(None, None, None), recent, []
    summary = await read_summary(cursor, scope)
    if not include_older or len(recent) < 5 or (summary.key is not None and summary.key >= recent[0].key):
        return summary, recent, []
    await cursor.execute(
        f"""
        SELECT 1 {_ELIGIBLE}
        AND {_ASSISTANT_KEY} < {_CUTOFF} AND {_USER_KEY} < {_CUTOFF}
        ORDER BY coalesce(a.memory_position, 0) DESC, a.created_at DESC, a.id DESC
        LIMIT 1 OFFSET 10
        """,
        scope | _key_parameters("cutoff", cutoff),
    )
    if await cursor.fetchone() is None:
        return summary, recent, []
    older = await _turns(
        cursor, scope, cutoff, before=recent[0].key, after=summary.key
    )
    return summary, recent, older


async def lock_authorization(cursor, scope: dict, citations: list[dict]) -> str:
    await cursor.execute(
        """
        SELECT shoppilot_checkpoint.lock_chat_authorization(
            %(customer)s, %(conversation)s, %(chunks)s::uuid[], %(documents)s::uuid[]
        )
        """,
        scope | {
            "chunks": [item["chunk_id"] for item in citations],
            "documents": [item["document_id"] for item in citations],
        },
    )
    return (await cursor.fetchone())[0]


async def previous_business_reference(cursor, scope: dict, cutoff: MemoryKey):
    await cursor.execute(
        f"""
        SELECT a.business_reference_kind, a.business_reference_ids
        {_ELIGIBLE}
          AND {_ASSISTANT_KEY} < {_CUTOFF} AND {_USER_KEY} < {_CUTOFF}
        ORDER BY coalesce(a.memory_position, 0) DESC, a.created_at DESC, a.id DESC
        LIMIT 1
        """,
        scope | _key_parameters("cutoff", cutoff),
    )
    return await cursor.fetchone()


async def save_summary(pool, scope: dict, old: SummaryRow, *, key: MemoryKey,
                       cutoff: MemoryKey, recent_floor: MemoryKey, text: str) -> bool:
    if not key < recent_floor < cutoff or (old.key is not None and key <= old.key):
        return False
    async with pool.connection() as conn, conn.cursor(row_factory=tuple_row) as cursor:
        if await lock_authorization(cursor, scope, []) != "allowed":
            return False
        await cursor.execute(
            f"""
            UPDATE public.conversations
            SET summary = %(text)s, summary_through_message_id = %(new)s
            WHERE id = %(conversation)s AND user_id = %(customer)s
              AND summary IS NOT DISTINCT FROM %(old_text)s
              AND summary_through_message_id IS NOT DISTINCT FROM %(old)s
              AND EXISTS (
                  SELECT 1 {_ELIGIBLE} AND a.id = %(new)s
                    AND {_ASSISTANT_KEY} < {_BEFORE} AND {_USER_KEY} < {_CUTOFF}
              )
            """,
            scope | {"text": text, "new": key[2], "old_text": old.text,
                     "old": old.message_id} | _key_parameters("before", recent_floor)
            | _key_parameters("cutoff", cutoff),
        )
        return cursor.rowcount == 1
