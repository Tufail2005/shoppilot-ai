"""Phase 13 Part 4 administrator handoff orchestration.

All authorization, eligibility and writes live in SQL. This layer only
validates the closed error vocabulary, commits explicitly, and reconciles a
lost commit acknowledgement against the durable receipt instead of retrying.
"""

import asyncio
import uuid
from typing import Callable

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled
from fastapi import HTTPException
from psycopg import Error, OperationalError, errors
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.repositories import ticket_handoff as handoff_repository
from app.schemas.ticket_handoff import (
    AdminTicketMessageIn,
    AdminTicketMessageOut,
    HandoffStateOut,
    ReturnToAiIn,
    ReturnToAiOut,
    TakeoverIn,
    TakeoverOut,
)

_ERRORS = {
    "takeover": {
        "invalid": (422, "Provide valid takeover fields."),
        "forbidden": (403, "Insufficient permissions"),
        "not_found": (404, "Ticket not found"),
        "stale_state": (409, "This ticket changed since it was loaded. Reload it."),
        "already_owned": (409, "You already own this ticket."),
        "owned_by_other": (409, "This ticket is assigned to another administrator."),
        "pending_review": (409, "A pending review must be decided before takeover."),
        "ineligible_state": (409, "This ticket cannot be taken over in its current state."),
        "idempotency_conflict": (409, "This request ID was already used for a different operation."),
    },
    "admin_message": {
        "invalid": (422, "Provide a valid message."),
        "forbidden": (403, "Insufficient permissions"),
        "not_found": (404, "Ticket not found"),
        "stale_state": (409, "This ticket changed since it was loaded. Reload it."),
        "not_owner": (409, "Take over this ticket before replying."),
        "owned_by_other": (409, "This ticket is assigned to another administrator."),
        "ineligible_state": (409, "A message cannot be added in the ticket's current state."),
        "clarification_pending": (409, "A customer clarification is already pending."),
        "idempotency_conflict": (409, "This request ID was already used for a different operation."),
    },
    "return_to_ai": {
        "invalid": (422, "Provide valid return-to-AI fields."),
        "forbidden": (403, "Insufficient permissions"),
        "not_found": (404, "Ticket not found"),
        "stale_state": (409, "This ticket changed since it was loaded. Reload it."),
        "not_owner": (409, "Take over this ticket before returning it to AI."),
        "owned_by_other": (409, "This ticket is assigned to another administrator."),
        "ineligible_state": (409, "Only an open human-owned ticket can return to AI."),
        "no_predecessor": (409, "This ticket has no previous processing generation."),
        "job_active": (409, "Ticket processing is already active."),
        "pending_review": (409, "A pending review must be decided before returning this ticket to AI."),
        "financial_review_pending": (
            409, "The linked order has a refund proposal awaiting a decision."
        ),
        "invalid_input": (422, "Select a valid customer message."),
        "no_new_input": (409, "The selected customer message predates the last AI generation."),
        "stale_input": (409, "A newer customer message exists. Reload and select it."),
        "idempotency_conflict": (409, "This request ID was already used for a different operation."),
    },
}

_MODELS = {
    "takeover": TakeoverOut,
    "admin_message": AdminTicketMessageOut,
    "return_to_ai": ReturnToAiOut,
}

# Ours and the queue's transient failures: never retried blindly.
_UNAVAILABLE = (
    TimeoutError, OperationalError, PoolTimeout, PoolClosed, TooManyRequests,
    errors.QueryCanceled, errors.LockNotAvailable, errors.SerializationFailure,
    errors.DeadlockDetected,
)


def _checked(operation: str, result: dict):
    if not isinstance(result, dict):
        raise HTTPException(404, "Ticket not found")
    if "error" in result:
        code, detail = _ERRORS[operation][result["error"]]
        raise HTTPException(code, detail)
    return _MODELS[operation].model_validate(result)


async def _deadlines(cursor) -> None:
    await cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    await cursor.execute("SET LOCAL statement_timeout = '3s'")
    await cursor.execute("SET LOCAL lock_timeout = '1s'")


async def _mutate(
    pool: AsyncConnectionPool,
    *,
    operation: str,
    run: Callable,
    params: tuple,
    reconcile: Callable,
    reconcile_params: tuple,
):
    checked = None
    commit_started = False
    try:
        async with asyncio.timeout(4), pool.connection(timeout=.5) as conn:
            async with conn.cursor() as cursor:
                await _deadlines(cursor)
                checked = _checked(operation, await run(cursor, params))
            await checkpoint_if_cancelled()
            with CancelScope(shield=True):
                commit_started = True
                try:
                    await conn.commit()
                except (*_UNAVAILABLE, asyncio.CancelledError):
                    # A lost acknowledgement leaves this session unsuitable
                    # for reconciliation, even if the pool would reuse it.
                    await conn.close()
                    raise
        return checked
    except _UNAVAILABLE:
        if not commit_started or checked is None:
            raise HTTPException(503, "The ticket handoff service is temporarily unavailable.") from None
        # The write connection is gone. Confirm the exact authorized receipt
        # in a fresh transaction; never retry the mutation.
        try:
            async with asyncio.timeout(4), pool.connection(timeout=.5) as conn, conn.cursor() as cursor:
                await _deadlines(cursor)
                receipt = await reconcile(cursor, reconcile_params)
                if receipt is not None:
                    confirmed = _checked(operation, receipt)
                    if confirmed.model_dump(exclude={"replayed"}) == checked.model_dump(exclude={"replayed"}):
                        return confirmed
        except HTTPException as exc:
            if exc.status_code == 403:
                raise
        except (*_UNAVAILABLE, Error, ValueError):
            pass
        raise HTTPException(503, "The ticket handoff outcome could not be confirmed.") from None
    except Error as exc:
        if exc.diag.constraint_name == "ticket_queue_capacity":
            raise
        raise HTTPException(500, "The ticket handoff could not be recorded.") from None


async def handoff_state(cursor, *, user_id: uuid.UUID, ticket_id: uuid.UUID) -> HandoffStateOut:
    result = await handoff_repository.handoff_state(cursor, user_id, ticket_id)
    if not isinstance(result, dict):
        raise HTTPException(404, "Ticket not found")
    if result.get("error") == "forbidden":
        raise HTTPException(403, "Insufficient permissions")
    if result.get("error") is not None:
        raise HTTPException(404, "Ticket not found")
    return HandoffStateOut.model_validate(result)


async def takeover(
    pool: AsyncConnectionPool, *, user_id: uuid.UUID, ticket_id: uuid.UUID, payload: TakeoverIn,
):
    params = (user_id, ticket_id, payload.client_request_id, payload.expected_state, payload.reason)
    reconcile_params = (
        user_id, ticket_id, "takeover", payload.client_request_id, payload.expected_state,
        None, None, None, payload.reason, None, None, None,
    )
    return await _mutate(
        pool, operation="takeover", run=handoff_repository.takeover, params=params,
        reconcile=handoff_repository.operation, reconcile_params=reconcile_params,
    )


async def post_message(
    pool: AsyncConnectionPool, *, user_id: uuid.UUID, ticket_id: uuid.UUID,
    payload: AdminTicketMessageIn,
):
    params = (
        user_id, ticket_id, payload.client_request_id, payload.expected_state,
        payload.visibility, payload.content, payload.request_reply,
    )
    reconcile_params = (
        user_id, ticket_id, "admin_message", payload.client_request_id, payload.expected_state,
        payload.visibility, payload.content, payload.request_reply, None, None, None, None,
    )
    return await _mutate(
        pool, operation="admin_message", run=handoff_repository.post_message, params=params,
        reconcile=handoff_repository.operation, reconcile_params=reconcile_params,
    )


async def return_to_ai(
    pool: AsyncConnectionPool, *, user_id: uuid.UUID, ticket_id: uuid.UUID, payload: ReturnToAiIn,
):
    params = (
        user_id, ticket_id, payload.client_request_id, payload.expected_state,
        payload.reason_code, payload.note, payload.input_message_id,
    )
    reconcile_params = (
        user_id, ticket_id, "return_to_ai", payload.client_request_id, payload.expected_state,
        None, None, None, None, payload.reason_code, payload.note, payload.input_message_id,
    )
    return await _mutate(
        pool, operation="return_to_ai", run=handoff_repository.return_to_ai, params=params,
        reconcile=handoff_repository.operation, reconcile_params=reconcile_params,
    )
