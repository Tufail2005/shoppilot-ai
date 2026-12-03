from uuid import UUID

from psycopg import AsyncCursor


async def document_list(
    cursor: AsyncCursor,
    actor: UUID,
    limit: int,
    offset: int,
    status: str | None,
    visibility: str | None,
    document_id: UUID | None,
) -> object:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_document_list("
        "%s,%s,%s,%s::public.document_status,%s::public.document_visibility,%s)",
        (actor, limit, offset, status, visibility, document_id),
    )
    row = await cursor.fetchone()
    return row[0] if row is not None else None


async def ai_operations(cursor: AsyncCursor, actor: UUID) -> object:
    await cursor.execute("SELECT shoppilot_ticket.admin_ai_operations(%s)", (actor,))
    row = await cursor.fetchone()
    return row[0] if row is not None else None
