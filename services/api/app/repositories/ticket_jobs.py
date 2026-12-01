"""Typed entry points to the ticket-processing database boundary."""

from uuid import UUID

from psycopg import AsyncCursor
from psycopg_pool import AsyncConnectionPool


class WorkerDatabase:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def call(self, statement: str, *parameters, before_commit=None):
        async with self.pool.connection(timeout=0.5) as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL statement_timeout = '1s'")
                await conn.execute("SET LOCAL lock_timeout = '750ms'")
                result = (await (await conn.execute(statement, parameters)).fetchone())[0]
                if before_commit is not None:
                    before_commit(result)
            return result


async def authorize_creation(cursor: AsyncCursor, customer: UUID, order: UUID | None) -> str:
    await cursor.execute("SELECT shoppilot_ticket.authorize_creation(%s,%s)", (customer, order))
    return (await cursor.fetchone())[0]


async def enqueue_initial(cursor: AsyncCursor, customer: UUID, ticket: UUID) -> UUID:
    await cursor.execute("SELECT shoppilot_ticket.enqueue_initial(%s,%s)", (customer, ticket))
    return (await cursor.fetchone())[0]


async def creation_scheduled(cursor: AsyncCursor, customer: UUID, ticket: UUID) -> bool:
    await cursor.execute("SELECT shoppilot_ticket.creation_scheduled(%s,%s)", (customer, ticket))
    return (await cursor.fetchone())[0]


async def processing_status(cursor: AsyncCursor, customer: UUID, ticket: UUID) -> dict:
    await cursor.execute("SELECT shoppilot_ticket.processing_status(%s,%s)", (customer, ticket))
    return (await cursor.fetchone())[0]


async def submit_reply(cursor: AsyncCursor, customer: UUID, ticket: UUID, payload) -> dict:
    await cursor.execute(
        "SELECT shoppilot_ticket.submit_reply(%s,%s,%s,%s,%s,%s,%s)",
        (customer, ticket, payload.client_message_id, payload.in_reply_to_message_id,
         payload.content, payload.order_id, payload.confirm_whole_refund),
    )
    return (await cursor.fetchone())[0]
