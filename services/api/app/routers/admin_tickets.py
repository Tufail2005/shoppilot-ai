"""Phase 13 Part 4 administrator ticket handoff routes."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.auth import require_role
from app.core.admission import admit_attempt
from app.core.request_limits import sanitized_validation_response
from app.db import DATABASE_UNAVAILABLE_ERRORS, get_db
from app.schemas.ticket_handoff import (
    AdminTicketMessageIn,
    AdminTicketMessageOut,
    HandoffStateOut,
    ReturnToAiIn,
    ReturnToAiOut,
    TakeoverIn,
    TakeoverOut,
)
from app.services import ticket_handoff as handoff_service


class TicketHandoffRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store(request: Request):
            try:
                response = await handler(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
                raise
            except RequestValidationError as exc:
                if request.method == "POST":
                    response = JSONResponse(
                        status_code=422, content={"detail": "Provide valid ticket handoff fields."},
                    )
                else:
                    response = await sanitized_validation_response(request, exc)
            except (*DATABASE_UNAVAILABLE_ERRORS, PoolTimeout, PoolClosed, TooManyRequests):
                response = JSONResponse(
                    status_code=503, content={"detail": "Database temporarily unavailable."},
                    headers={"Retry-After": "1"},
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return no_store


router = APIRouter(
    prefix="/admin/tickets",
    tags=["admin"],
    route_class=TicketHandoffRoute,
)

admin_access = require_role("admin")


@router.get("/{ticket_id}/handoff-state", response_model=HandoffStateOut)
async def handoff_state(
    ticket_id: uuid.UUID,
    response: Response,
    current_user: Annotated[dict, Depends(admin_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    async with pool.connection(timeout=.5) as conn, conn.cursor() as cursor:
        await cursor.execute("SET LOCAL statement_timeout = '2s'")
        return await handoff_service.handoff_state(
            cursor, user_id=uuid.UUID(current_user["id"]), ticket_id=ticket_id,
        )


@router.post("/{ticket_id}/takeover", response_model=TakeoverOut)
async def takeover(
    ticket_id: uuid.UUID,
    payload: TakeoverIn,
    current_user: Annotated[dict, Depends(admin_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    await admit_attempt(pool, "admin_write", current_user["id"])
    return await handoff_service.takeover(
        pool, user_id=uuid.UUID(current_user["id"]), ticket_id=ticket_id, payload=payload,
    )


@router.post("/{ticket_id}/messages", response_model=AdminTicketMessageOut, status_code=201)
async def post_message(
    ticket_id: uuid.UUID,
    payload: AdminTicketMessageIn,
    current_user: Annotated[dict, Depends(admin_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    await admit_attempt(pool, "admin_write", current_user["id"])
    return await handoff_service.post_message(
        pool, user_id=uuid.UUID(current_user["id"]), ticket_id=ticket_id, payload=payload,
    )


@router.post("/{ticket_id}/return-to-ai", response_model=ReturnToAiOut)
async def return_to_ai(
    ticket_id: uuid.UUID,
    payload: ReturnToAiIn,
    current_user: Annotated[dict, Depends(admin_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    await admit_attempt(pool, "admin_write", current_user["id"])
    return await handoff_service.return_to_ai(
        pool, user_id=uuid.UUID(current_user["id"]), ticket_id=ticket_id, payload=payload,
    )
