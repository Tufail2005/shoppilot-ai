"""Administrator escalation repository.

Functions are granted narrowly to ``shoppilot_api``. The application role holds no
privilege on ``public.escalations`` or on any ``shoppilot_ticket`` table, so
raw ``proposed_action`` JSONB and private financial source references are
not reachable from application SQL.
"""

from psycopg import AsyncCursor


async def queue(
    cursor: AsyncCursor,
    *,
    status: str,
    escalation_type: str | None,
    limit: int,
    offset: int,
) -> dict:
    await cursor.execute(
        """
        SELECT shoppilot_ticket.admin_escalation_queue(%s, %s, %s, %s)
        """,
        [status, escalation_type, limit, offset],
    )
    return (await cursor.fetchone())[0]


async def review_facts(
    cursor: AsyncCursor,
    *,
    escalation_id,
) -> dict | None:
    await cursor.execute(
        """
        SELECT shoppilot_ticket.escalation_review_facts(%s)
        """,
        [escalation_id],
    )
    return (await cursor.fetchone())[0]


async def decide(cursor: AsyncCursor, params: tuple) -> dict:
    await cursor.execute(
        "SELECT shoppilot_ticket.decide_escalation(%s,%s,%s,%s,%s,%s)", params,
    )
    return (await cursor.fetchone())[0]


async def decision_receipt(cursor: AsyncCursor, params: tuple) -> dict | None:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_escalation_decision(%s,%s,%s,%s,%s,%s)", params,
    )
    return (await cursor.fetchone())[0]


async def complete_ticket_resumption(
    cursor: AsyncCursor,
    *,
    actor_id,
    escalation_id,
) -> dict:
    await cursor.execute(
        "SELECT public.complete_ticket_escalation_resumption(%s, %s)",
        (actor_id, escalation_id),
    )
    return (await cursor.fetchone())[0]
