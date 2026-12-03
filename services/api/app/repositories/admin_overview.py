from uuid import UUID

from psycopg import AsyncCursor


async def snapshot(cursor: AsyncCursor, actor: UUID) -> object:
    await cursor.execute("SELECT shoppilot_ticket.admin_overview(%s)", (actor,))
    row = await cursor.fetchone()
    return row[0] if row is not None else None
