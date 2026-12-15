import uuid
from typing import Annotated

from anyio import CancelScope, create_task_group
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool

from app.auth import get_current_user
from app.core.admission import admit_attempt
from app.db import get_db
from app.schemas.chat_tools import CanonicalUUID, ConfirmTicket
from app.schemas.tickets import (
    TicketCreateIn,
    TicketListOut,
    TicketMessageListOut,
    TicketMessageOut,
    TicketOut,
    TicketPatchIn,
    TicketPriority,
    TicketProcessingOut,
    TicketReadOut,
    TicketReplyIn,
    TicketStatus,
)
from app.services import tickets as tickets_service
from app.services.chat_tools import execute_confirmation


class TicketRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def sanitized(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                if request.method != "POST":
                    raise
                fields = {
                    "subject": "Enter a subject with 3 to 200 characters.",
                    "description": "Enter a description with at most 5,000 characters.",
                    "order_id": "Select a valid related order.",
                    "client_request_id": "Provide a valid ticket request ID.",
                    "client_message_id": "Provide a valid reply request ID.",
                    "in_reply_to_message_id": "Select a valid clarification.",
                    "content": "Enter a valid bounded reply.",
                }
                details = []
                for error in exc.errors():
                    loc = error["loc"]
                    field = loc[-1] if loc and loc[-1] in fields else "body"
                    details.append({
                        "loc": ["body", field],
                        "msg": fields.get(field, "Provide valid ticket fields."),
                        "type": "invalid_ticket_request",
                    })
                return JSONResponse(status_code=422, content={"detail": details})

        return sanitized


router = APIRouter(
    prefix="/tickets",
    tags=["tickets"],
    route_class=TicketRoute,
)


@router.get("", response_model=TicketListOut, response_model_exclude_unset=True)
async def list_tickets(
    current_user: Annotated[dict, Depends(get_current_user)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    customer_view: bool = False,
    status_filter: TicketStatus | None = Query(default=None, alias="status"),
    priority: TicketPriority | None = None,
    order_id: CanonicalUUID | None = None,
    include_customer_label: bool = False,
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            items, total = await tickets_service.list_tickets(
                cursor,
                user_id=user_id,
                limit=limit,
                offset=offset,
                customer_view=customer_view,
                status=status_filter,
                priority=priority,
                order_id=uuid.UUID(order_id) if order_id is not None else None,
                include_customer_label=include_customer_label,
            )

    return TicketListOut(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "",
    response_model=TicketOut,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Creation key reused with different validated details"}},
)
async def create_ticket(
    request: Request,
    payload: TicketCreateIn,
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])

    if payload.client_request_id is not None:
        await admit_attempt(pool, "ticket_attempt", user_id)
        async def watch_disconnect(scope):
            while (await request.receive())["type"] != "http.disconnect":
                pass
            scope.cancel()

        # Keep HTTP exception handling outside the task group and stop the
        # watcher after this request, including validation and database errors.
        error = None
        with CancelScope() as scope:
            async with create_task_group() as tasks:
                tasks.start_soon(watch_disconnect, scope)
                try:
                    return await execute_confirmation(
                        pool, user_id=user_id, args=ConfirmTicket.model_validate(payload.model_dump()),
                    )
                except Exception as exc:
                    error = exc
                finally:
                    tasks.cancel_scope.cancel()
        if error is not None:
            if isinstance(error, tickets_service.DuplicateOpenTicketError):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"An open ticket ({error.ticket['id']}) already exists for this issue.",
                ) from None
            raise error
        return JSONResponse(status_code=499, content={"detail": "Client disconnected"})

    await admit_attempt(pool, "ticket_attempt", user_id)
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            try:
                ticket = await tickets_service.create_ticket(
                    cursor,
                    user_id=user_id,
                    subject=payload.subject,
                    description=payload.description,
                    order_id=payload.order_id,
                    client_request_id=payload.client_request_id,
                )
            except tickets_service.DuplicateOpenTicketError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"An open ticket ({exc.ticket['id']}) already exists for this issue.",
                ) from None

    return ticket


@router.get("/{ticket_id}", response_model=TicketReadOut, response_model_exclude_unset=True)
async def get_ticket(
    ticket_id: uuid.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    customer_view: bool = False,
    include_customer_label: bool = False,
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            ticket = await tickets_service.get_ticket(
                cursor,
                user_id=user_id,
                ticket_id=ticket_id,
                customer_view=customer_view,
                include_customer_label=include_customer_label,
            )

    return ticket


@router.get("/{ticket_id}/messages", response_model=TicketMessageListOut)
async def list_ticket_messages(
    ticket_id: uuid.UUID,
    current_user: Annotated[dict, Depends(get_current_user)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    customer_view: bool = False,
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            items, total = await tickets_service.list_ticket_messages(
                cursor,
                user_id=user_id,
                ticket_id=ticket_id,
                limit=limit,
                offset=offset,
                customer_view=customer_view,
            )

    return TicketMessageListOut(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{ticket_id}/processing", response_model=TicketProcessingOut)
async def processing_status(
    ticket_id: uuid.UUID, response: Response,
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    async with pool.connection(timeout=.5) as conn, conn.cursor() as cursor:
        await cursor.execute("SET LOCAL statement_timeout = '2s'")
        await cursor.execute("SET LOCAL lock_timeout = '1s'")
        return await tickets_service.processing_status(
            cursor, user_id=uuid.UUID(current_user["id"]), ticket_id=ticket_id,
        )


@router.post("/{ticket_id}/messages", response_model=TicketMessageOut, status_code=201)
async def reply_to_ticket(
    ticket_id: uuid.UUID, payload: TicketReplyIn,
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    await admit_attempt(pool, "customer_reply", uuid.UUID(current_user["id"]))
    async with pool.connection(timeout=.5) as conn, conn.cursor() as cursor:
        await cursor.execute("SET LOCAL statement_timeout = '2s'")
        await cursor.execute("SET LOCAL lock_timeout = '1s'")
        return await tickets_service.reply(
            cursor, user_id=uuid.UUID(current_user["id"]), ticket_id=ticket_id,payload=payload,
        )


@router.patch("/{ticket_id}", response_model=TicketOut)
async def update_ticket(
    ticket_id: uuid.UUID,
    payload: TicketPatchIn,
    current_user: Annotated[dict, Depends(get_current_user)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    user_id = uuid.UUID(current_user["id"])

    # Only explicitly provided fields are included in the update.
    updates = payload.model_dump(exclude_unset=True)

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            ticket = await tickets_service.update_ticket(
                cursor,
                user_id=user_id,
                ticket_id=ticket_id,
                updates=updates,
            )

    return ticket
