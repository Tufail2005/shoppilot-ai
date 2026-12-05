from uuid import UUID

from psycopg import AsyncCursor

from app.schemas.admin_analytics import AnalyticsQuery


async def snapshot(cursor: AsyncCursor, actor: UUID, query: AnalyticsQuery) -> str:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_analytics(%s, %s, NULL, NULL)::text",
        (actor, int(query.range[:-1])),
    )
    return (await cursor.fetchone())[0]


async def still_admin(cursor: AsyncCursor, actor: UUID) -> bool:
    await cursor.execute(
        """
        SELECT shoppilot_ticket.account_is_active(%s)
          AND EXISTS (SELECT 1 FROM public.profiles WHERE id = %s AND role = 'admin')
        """,
        (actor, actor),
    )
    return (await cursor.fetchone())[0]
