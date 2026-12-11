import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from app.auth import get_current_user
from app.core.request_limits import sanitized_validation_response
from app.db import DATABASE_UNAVAILABLE_ERRORS, get_db
from app.schemas.chat_tools import CanonicalUUID
from app.schemas.orders import (
    OrderCancelIn,
    OrderCancellationOut,
    OrderCreateIn,
    OrderDetailOut,
    OrderLifecycleOut,
    OrderListOut,
    OrderReturnIn,
    OrderReturnOut,
    OrderStatus,
)
from app.schemas.payments import PaymentListOut, PaymentSimulateIn, PaymentSimulationOut
from app.services import cancellations as cancellations_service
from app.services import orders as orders_service
from app.services import payments as payments_service
from app.services import returns as returns_service


class OrderRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def wrapped(request: Request):
            if not (
                request.url.path.endswith("/payments")
                or request.url.path.endswith("/cancel")
                or request.url.path.endswith("/returns")
                or request.url.path.endswith("/lifecycle")
            ):
                return await handler(request)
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
                    content={"detail": "Database temporarily unavailable"},
                    headers={"Retry-After": "1"},
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return wrapped


router = APIRouter(
    prefix="/orders",
    tags=["orders"],
    route_class=OrderRoute,
)


@router.get("", response_model=OrderListOut, response_model_exclude_unset=True)
async def list_orders(
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    customer_view: bool = False,
    status: OrderStatus | None = None,
    order_id: CanonicalUUID | None = None,
    include_item_summary: bool = False,
    include_customer_label: bool = False,
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            items, total = await orders_service.list_orders(
                cursor,
                user_id=user_id,
                limit=limit,
                offset=offset,
                customer_view=customer_view,
                status=status,
                order_id=uuid.UUID(order_id) if order_id is not None else None,
                include_item_summary=include_item_summary,
                include_customer_label=include_customer_label,
            )

    return OrderListOut(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{order_id}", response_model=OrderDetailOut, response_model_exclude_unset=True)
async def get_order(
    order_id: uuid.UUID,
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    customer_view: bool = False,
    include_customer_label: bool = False,
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            order = await orders_service.get_order(
                cursor,
                user_id=user_id,
                order_id=order_id,
                customer_view=customer_view,
                include_customer_label=include_customer_label,
            )

    return order


@router.get("/{order_id}/lifecycle", response_model=OrderLifecycleOut, response_model_exclude_unset=True)
async def get_order_lifecycle(
    order_id: uuid.UUID,
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    customer_view: bool = False,
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            return await orders_service.get_order_lifecycle(
                cursor,
                user_id=user_id,
                order_id=order_id,
                customer_view=customer_view,
            )


@router.post("", response_model=OrderDetailOut, response_model_exclude_unset=True, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreateIn,
    response: Response,
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                order, replayed = await orders_service.create_order(
                    cursor,
                    user_id=user_id,
                    mode=payload.mode,
                    items=payload.items,
                    client_request_id=payload.client_request_id,
                )

    if replayed:
        response.status_code = status.HTTP_200_OK
    return order


@router.post(
    "/{order_id}/payments",
    response_model=PaymentSimulationOut,
    response_model_exclude_unset=True,
    status_code=status.HTTP_201_CREATED,
)
async def simulate_order_payment(
    order_id: uuid.UUID,
    payload: PaymentSimulateIn,
    response: Response,
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes exclusively from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    expired_conflict: payments_service.OrderExpiredConflict | None = None
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                try:
                    result, replayed = await payments_service.simulate_payment(
                        cursor,
                        user_id=user_id,
                        order_id=order_id,
                        outcome=payload.outcome,
                        client_request_id=payload.client_request_id,
                        failure_reason=payload.failure_reason,
                    )
                except payments_service.OrderExpiredConflict as exc:
                    # Exit transaction normally so the lazy expiry reconciliation commits.
                    expired_conflict = exc

    if expired_conflict is not None:
        raise expired_conflict

    if replayed:
        response.status_code = status.HTTP_200_OK
    return result


@router.get(
    "/{order_id}/payments",
    response_model=PaymentListOut,
    response_model_exclude_unset=True,
)
async def list_order_payments(
    order_id: uuid.UUID,
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    limit: int = Query(default=20, ge=1, le=50),
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes exclusively from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.cursor() as cursor:
            items = await payments_service.list_order_payments(
                cursor,
                user_id=user_id,
                order_id=order_id,
                limit=limit,
            )

    return PaymentListOut(items=items)


@router.post(
    "/{order_id}/cancel",
    response_model=OrderCancellationOut,
    response_model_exclude_unset=True,
    status_code=status.HTTP_200_OK,
)
async def cancel_order(
    order_id: uuid.UUID,
    payload: OrderCancelIn,
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes exclusively from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                result, _ = await cancellations_service.cancel_order(
                    cursor,
                    user_id=user_id,
                    order_id=order_id,
                    client_request_id=payload.client_request_id,
                    reason=payload.reason,
                    allow_admin=False,
                )

    return result


@router.post(
    "/{order_id}/returns",
    response_model=OrderReturnOut,
    response_model_exclude_unset=True,
    status_code=status.HTTP_201_CREATED,
)
async def initiate_order_return(
    order_id: uuid.UUID,
    payload: OrderReturnIn,
    response: Response,
    current_user: Annotated[
        dict,
        Depends(get_current_user),
    ],
    pool: AsyncConnectionPool = Depends(get_db),
):
    # Identity comes exclusively from the verified Supabase JWT.
    user_id = uuid.UUID(current_user["id"])

    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cursor:
                result, replayed = await returns_service.initiate_return(
                    cursor,
                    user_id=user_id,
                    order_id=order_id,
                    client_request_id=payload.client_request_id,
                    reason=payload.reason,
                )

    if replayed:
        response.status_code = status.HTTP_200_OK
    return result
