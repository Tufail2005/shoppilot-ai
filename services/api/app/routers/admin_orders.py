import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.auth import require_role
from app.core.request_limits import sanitized_validation_response
from app.db import DATABASE_UNAVAILABLE_ERRORS, get_db
from app.schemas.orders import AdminOrderStatusUpdateIn, OrderDetailOut
from app.services import orders as orders_service


class AdminOrderRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def no_store(request: Request):
            try:
                response = await handler(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
                raise
            except RequestValidationError as exc:
                response = await sanitized_validation_response(request, exc)
            except (*DATABASE_UNAVAILABLE_ERRORS, PoolTimeout, PoolClosed, TooManyRequests):
                response = JSONResponse(
                    status_code=503,
                    content={"detail": "Database temporarily unavailable."},
                    headers={"Retry-After": "1"},
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return no_store


router = APIRouter(
    prefix="/admin/orders",
    tags=["admin"],
    route_class=AdminOrderRoute,
)

admin_orders_access = require_role("admin")


@router.post(
    "/{order_id}/status",
    response_model=OrderDetailOut,
    response_model_exclude_unset=True,
)
async def advance_order_status(
    order_id: uuid.UUID,
    payload: AdminOrderStatusUpdateIn,
    current_user: Annotated[dict, Depends(admin_orders_access)],
    pool: AsyncConnectionPool = Depends(get_db),
) -> OrderDetailOut:
    # Actor identity is derived strictly from the verified JWT/role check.
    actor_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                order = await orders_service.admin_advance_order_status(
                    cursor,
                    actor_id=actor_id,
                    order_id=order_id,
                    target_status=payload.status,
                )

    return order
