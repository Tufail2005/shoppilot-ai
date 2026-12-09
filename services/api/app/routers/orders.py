import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from psycopg_pool import AsyncConnectionPool

from app.auth import get_current_user
from app.db import get_db
from app.schemas.chat_tools import CanonicalUUID
from app.schemas.orders import OrderCreateIn, OrderDetailOut, OrderListOut, OrderStatus
from app.services import orders as orders_service


router = APIRouter(
    prefix="/orders",
    tags=["orders"],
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
