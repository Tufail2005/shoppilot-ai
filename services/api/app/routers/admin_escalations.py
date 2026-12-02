import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.auth import require_role
from app.core.admission import admit_attempt
from app.core.request_limits import sanitized_validation_response
from app.db import DATABASE_UNAVAILABLE_ERRORS, get_db
from app.schemas.escalations import (
    EscalationDetailOut,
    EscalationDecisionIn,
    EscalationDecisionOut,
    EscalationListOut,
    EscalationRejectIn,
    EscalationStatus,
    EscalationType,
)
from app.services import escalations as escalations_service


class EscalationRoute(APIRoute):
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
                        status_code=422, content={"detail": "Provide valid escalation decision fields."},
                    )
                else:
                    response = await sanitized_validation_response(request, exc)
            except (*DATABASE_UNAVAILABLE_ERRORS, PoolTimeout, PoolClosed, TooManyRequests):
                # Dependency failures can happen before the decision service
                # takes over (for example during the initial admin lookup).
                response = JSONResponse(
                    status_code=503, content={"detail": "Database temporarily unavailable."},
                    headers={"Retry-After": "1"},
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return no_store


router = APIRouter(
    prefix="/admin/escalations",
    tags=["admin"],
    route_class=EscalationRoute,
)

# Administrator-only. The service repeats the current-role check inside the
# read transaction; neither layer trusts a client-supplied role or actor.
escalations_access = require_role("admin")


async def _begin_read_snapshot(cursor) -> None:
    # Each endpoint reads through one SQL statement, so the row set and the
    # total count come from the same snapshot without an explicit isolation
    # level. No row locks are taken: review is read-only in Part 1.
    await cursor.execute("SET LOCAL statement_timeout = '2s'")


@router.get("", response_model=EscalationListOut)
async def list_escalations(
    response: Response,
    current_user: Annotated[dict, Depends(escalations_access)],
    escalation_status: Annotated[EscalationStatus, Query(alias="status")] = "pending",
    escalation_type: Annotated[EscalationType | None, Query(alias="type")] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=100000)] = 0,
    pool: AsyncConnectionPool = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await _begin_read_snapshot(cursor)
            return await escalations_service.list_escalations(
                cursor,
                user_id=uuid.UUID(current_user["id"]),
                escalation_status=escalation_status,
                escalation_type=escalation_type,
                limit=limit,
                offset=offset,
            )


@router.get("/{escalation_id}", response_model=EscalationDetailOut)
async def get_escalation(
    escalation_id: uuid.UUID,
    response: Response,
    current_user: Annotated[dict, Depends(escalations_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            await _begin_read_snapshot(cursor)
            return await escalations_service.get_escalation(
                cursor,
                user_id=uuid.UUID(current_user["id"]),
                escalation_id=escalation_id,
            )


@router.post("/{escalation_id}/approve", response_model=EscalationDecisionOut)
async def approve_escalation(
    escalation_id: uuid.UUID, payload: EscalationDecisionIn,
    current_user: Annotated[dict, Depends(escalations_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    await admit_attempt(pool, "admin_write", current_user["id"])
    return await escalations_service.decide(
        pool, user_id=uuid.UUID(current_user["id"]), escalation_id=escalation_id, action="approve", payload=payload,
    )


@router.post("/{escalation_id}/reject", response_model=EscalationDecisionOut)
async def reject_escalation(
    escalation_id: uuid.UUID, payload: EscalationRejectIn,
    current_user: Annotated[dict, Depends(escalations_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    await admit_attempt(pool, "admin_write", current_user["id"])
    return await escalations_service.decide(
        pool, user_id=uuid.UUID(current_user["id"]), escalation_id=escalation_id, action="reject", payload=payload,
    )


@router.post("/{escalation_id}/acknowledge", response_model=EscalationDecisionOut)
async def acknowledge_escalation(
    escalation_id: uuid.UUID, payload: EscalationDecisionIn,
    current_user: Annotated[dict, Depends(escalations_access)],
    pool: AsyncConnectionPool = Depends(get_db),
):
    await admit_attempt(pool, "admin_write", current_user["id"])
    return await escalations_service.decide(
        pool, user_id=uuid.UUID(current_user["id"]), escalation_id=escalation_id, action="acknowledge", payload=payload,
    )
