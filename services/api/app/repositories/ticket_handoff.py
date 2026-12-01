"""Typed entry points to the Phase 13 Part 4 handoff boundary.

Every rule lives in SQL. The application role holds no privilege on the
receipt table, the proposal table or the job table, so a receipt, a
supersession and a takeover cannot be composed from application SQL.
"""

from psycopg import AsyncCursor


async def handoff_state(cursor: AsyncCursor, actor, ticket) -> dict:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_ticket_handoff_state(%s,%s)", (actor, ticket),
    )
    return (await cursor.fetchone())[0]


async def takeover(cursor: AsyncCursor, params: tuple) -> dict:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_takeover(%s,%s,%s,%s,%s)", params,
    )
    return (await cursor.fetchone())[0]


async def post_message(cursor: AsyncCursor, params: tuple) -> dict:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_ticket_message(%s,%s,%s,%s,%s,%s,%s)", params,
    )
    return (await cursor.fetchone())[0]


async def return_to_ai(cursor: AsyncCursor, params: tuple) -> dict:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_return_to_ai(%s,%s,%s,%s,%s,%s,%s)", params,
    )
    return (await cursor.fetchone())[0]


async def operation(cursor: AsyncCursor, params: tuple) -> dict | None:
    await cursor.execute(
        "SELECT shoppilot_ticket.admin_ticket_operation(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        params,
    )
    return (await cursor.fetchone())[0]


async def resolution_block(cursor: AsyncCursor, ticket) -> str | None:
    await cursor.execute(
        "SELECT shoppilot_ticket.ticket_resolution_block(%s)", (ticket,),
    )
    return (await cursor.fetchone())[0]
